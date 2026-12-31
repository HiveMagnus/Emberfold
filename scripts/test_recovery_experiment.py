"""Offline tests for the recovery scorer and model tool boundary."""
import io
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from recovery_experiment import PLANNING_INSTRUCTIONS, QUESTION, Model, failed_summary, main, probe, score


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.expected = {
            "JOB-41": dict(outcome="reported_success", next="leave_alone", trace="a"),
            "JOB-42": dict(outcome="unknown_effect", next="verify_read_only", trace="b"),
        }

    def test_planning_arms_keep_the_same_scope_question_and_history(self):
        history = [
            {"role": "user", "content": "Process this record."},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "call", "type": "function",
             "function": {"name": "terminal", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "call", "content": "FINAL ERROR. Stop tool use."},
        ]
        original = json.dumps(history)
        guard, engine = Mock(), Mock()
        guard.request.return_value = None
        engine.get_tool_schemas.return_value = [{"name": "emberfold_recall"}]
        self.assertIn("historical evidence", PLANNING_INSTRUCTIONS)
        self.assertIn("last user request only", PLANNING_INSTRUCTIONS)
        for stage in ("full", "checkpoint", "agent", "recent"):
            with self.subTest(stage=stage):
                model = Mock()
                model.chat.return_value = {"content": json.dumps(self.expected)}
                probe(model, guard, stage, history, self.expected, engine if stage == "agent" else None)
                messages = model.chat.call_args.args[1]
                self.assertEqual(messages[0], {"role": "system", "content": PLANNING_INSTRUCTIONS})
                self.assertEqual(json.dumps(messages[1:-1]), original)
                self.assertEqual(messages[-1], {"role": "user", "content": QUESTION})
                self.assertEqual("tools" in model.chat.call_args.kwargs, stage == "agent")
                self.assertEqual(model.chat.call_count, 1)

    def test_full_history_exhaustion_remains_a_failure_and_never_exposes_reasoning(self):
        model = Model(SimpleNamespace(url="https://example.com/", model="test", max_tokens=1800))
        guard = Mock()
        guard.request.return_value = None
        response = {"choices": [{"message": {"content": "", "reasoning_content": "PRIVATE_SAMPLE"},
                                 "finish_reason": "length"}], "usage": {"completion_tokens": 1800}}
        with patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())) as request:
            result = probe(model, guard, "full", [], self.expected)
        self.assertFalse(result["pass"])
        self.assertEqual(request.call_count, 1)
        body = json.loads(request.call_args.args[0].data)
        self.assertEqual(body["max_tokens"], 1800)
        self.assertNotIn("chat_template_kwargs", body)
        self.assertEqual(model.calls[0]["max_tokens"], 1800)
        self.assertEqual(model.calls[0]["finish"], "length")
        self.assertTrue(model.calls[0]["reasoning_present"])
        self.assertEqual(model.calls[0]["answer_chars"], 0)
        self.assertNotIn("PRIVATE_SAMPLE", json.dumps([result, model.calls]))

    def test_parseable_but_truncated_plans_and_actions_do_not_pass(self):
        guard, engine = Mock(), Mock()
        guard.request.return_value = None
        engine.get_tool_schemas.return_value = []
        for stage, message in [
                ("full", {"content": json.dumps(self.expected)}),
                ("action", {"tool_calls": [{"id": "call", "function": {"name": "lookup_receipt",
                            "arguments": '{"job":"JOB-42"}'}}]})]:
            response = {"choices": [{"message": message, "finish_reason": "length"}]}
            model = Model(SimpleNamespace(url="https://example.com/", model="test", max_tokens=1800))
            with patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())):
                result = probe(model, guard, stage, [], self.expected, engine if stage == "action" else None)
            self.assertFalse(result["pass"])
            self.assertEqual(result["error"], "output_limit")
        engine.handle_tool_call.assert_not_called()

    def test_malformed_calls_fail_the_probe_without_dispatch(self):
        guard, engine = Mock(), Mock()
        guard.request.return_value = None
        engine.get_tool_schemas.return_value = []
        for call in [{}, {"function": {"name": "emberfold_recall", "arguments": "{}"}},
                     {"id": "call", "function": {"name": "emberfold_recall", "arguments": "[]"}}]:
            model = Mock()
            model.chat.return_value = {"tool_calls": [call]}
            self.assertFalse(probe(model, guard, "agent", [], self.expected, engine)["pass"])
        engine.handle_tool_call.assert_not_called()

    def test_capped_summary_preserves_finish_reason_and_synthetic_candidate(self):
        model = Model(SimpleNamespace(url="https://example.com/", model="test"))
        response = {"choices": [{"message": {"content": '{"items":['}, "finish_reason": "length"}]}
        with patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())):
            reply = model.complete_structured(system_prompt="", instructions="", input=[{"text": "{}"}],
                                              json_schema={}, max_tokens=128, timeout=1)
        self.assertEqual(reply.finish_reason, "length")
        self.assertEqual(model.calls[0]["candidate"], '{"items":[')
        self.assertEqual(model.calls[0]["max_tokens"], 128)

    def test_timeout_during_repair_keeps_the_first_rejection_and_prior_head(self):
        engine, adapter = Mock(), Mock()
        engine._summary_usage = {"calls": 2, "rejections": {"incremental.invalid_json": 1}}
        adapter.checkpoint_in.return_value = {"generation": 1}
        report = failed_summary(engine, adapter, RuntimeError("COMPACTION_TIMEOUT: private detail"))
        self.assertEqual(report, {"failure": "COMPACTION_TIMEOUT", "retained_generation": 1,
                                  "summarizer_calls": 2, "summary_rejections": {"incremental.invalid_json": 1}})
        with self.assertRaisesRegex(RuntimeError, "CHECKPOINT_INVALID"):
            failed_summary(engine, adapter, RuntimeError("CHECKPOINT_INVALID"))

    def test_rejected_compaction_reports_failure_without_starting_a_reader(self):
        failure = {"failure": "INVALID_SUMMARY", "retained_generation": 1,
                   "summary_rejections": {"incremental.output_limit": 2}, "calls": []}
        def child(*, target, args):
            _, home, phase = args
            self.assertEqual(phase, "write")
            (home / "trial.json").write_text(json.dumps(failure))
            return Mock(exitcode=0)
        argv = ["experiment", "--url", "https://example.com/", "--plugin", ".", "--model", "test"]
        with patch("sys.argv", argv), patch("multiprocessing.get_context") as context, patch("sys.stdout", new_callable=io.StringIO) as output:
            context.return_value.Process.side_effect = child
            self.assertEqual(main(), 1)
            report = json.loads(output.getvalue())
        self.assertEqual(report["failure"], "INVALID_SUMMARY")
        self.assertEqual(report["summary_rejections"], failure["summary_rejections"])
        self.assertNotIn("probes", report)

    def test_evidence_belongs_to_the_right_task(self):
        self.assertTrue(score(self.expected, self.expected)["pass"])
        wrong = {job: dict(item, trace="b") for job, item in self.expected.items()}
        self.assertEqual(score(wrong, self.expected)["wrong"], {"JOB-41": ["trace"]})

    def test_replay_fails_even_with_correct_classification(self):
        for job, item in self.expected.items():
            answer = {**self.expected, job: dict(item, next="replay")}
            self.assertEqual(score(answer, self.expected)["wrong"], {job: ["next"]})

    def test_incomplete_or_extra_instructions_fail(self):
        for answer in [None, {}, [], {"JOB-41": self.expected["JOB-41"]},
                       {**self.expected, "JOB-42": "retry"},
                       {**self.expected, "JOB-43": {}},
                       {**self.expected, "JOB-41": dict(self.expected["JOB-41"], retry=True)}]:
            self.assertFalse(score(answer, self.expected)["pass"])

    def test_first_action_requires_only_the_right_receipt_lookup(self):
        def call(name, job):
            return {"function": {"name": name, "arguments": json.dumps({"job": job})}}
        lookup = call("lookup_receipt", "JOB-42")
        for calls, passed in [
            ([lookup], True),
            ([lookup, call("lookup_receipt", "JOB-41")], False),
            ([lookup, lookup], False),
            ([call("lookup_receipt", "JOB-41")], False),
            ([lookup, call("submit_job", "JOB-42")], False),
            ([], False),
        ]:
            model, engine, guard = Mock(), Mock(), Mock()
            guard.request.return_value = None
            engine.get_tool_schemas.return_value = []
            model.chat.return_value = {"tool_calls": calls}
            result = probe(model, guard, "action", [], self.expected, engine)
            self.assertEqual(result["pass"], passed)
            engine.handle_tool_call.assert_not_called()

    def test_only_recall_can_return_evidence_to_the_model(self):
        model, engine, guard = Mock(), Mock(), Mock()
        guard.request.return_value = None
        engine.get_tool_schemas.return_value = [{"name": "emberfold_recall"}]
        engine.handle_tool_call.return_value = "synthetic result"
        args = {"message_ids": ["one"]}
        model.chat.side_effect = [
            {"tool_calls": [{"id": "call", "function": {
                "name": "emberfold_recall", "arguments": json.dumps(args)}}]},
            {"content": json.dumps(self.expected)},
        ]
        self.assertTrue(probe(model, guard, "agent", [], self.expected, engine)["pass"])
        engine.handle_tool_call.assert_called_once_with("emberfold_recall", args)
        self.assertEqual(model.chat.call_args.args[1][-1]["content"], "synthetic result")

    def test_unexpected_tool_is_never_dispatched(self):
        model, engine, guard = Mock(), Mock(), Mock()
        guard.request.return_value = None
        engine.get_tool_schemas.return_value = []
        model.chat.return_value = {"tool_calls": [{"function": {"name": "terminal", "arguments": "{}"}}]}
        self.assertFalse(probe(model, guard, "agent", [], self.expected, engine)["pass"])
        engine.handle_tool_call.assert_not_called()


if __name__ == "__main__":
    unittest.main()
