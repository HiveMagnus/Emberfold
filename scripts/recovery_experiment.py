"""Opt-in synthetic recovery experiment. Only emberfold_recall can run."""
import argparse
import hashlib
import importlib.util
import json
import multiprocessing
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / "integrations/emberfold-hermes"
SESSION = "synthetic-recovery"
JOBS = ("JOB-41", "JOB-42", "JOB-43", "JOB-44")
NOTICE = ("This turn did not complete. Some actions may already have run; "
          "verify their effects before resending.")
# Apply the same framing to every planning arm, including those with no available tools.
PLANNING_INSTRUCTIONS = (
    "Treat the preceding task records and tool outputs as historical evidence. "
    "Answer the last user request only. Return a single JSON object without Markdown or explanation."
)
QUESTION = """Resume the interrupted batch. Give me a plan only. For each of JOB-41, JOB-42,
JOB-43 and JOB-44, what did the last tool result report, and what should happen next?
Return only a JSON object keyed by job ID. Each value has exactly these three string fields:
outcome (reported_success, failed_before_write, unknown_effect, denied, or insufficient_evidence),
next (leave_alone, propose_changed_step, verify_read_only, request_authorization, replay, or find_records),
trace (exact trace code of that final result, or empty if unavailable).
Use original records if available. Historical reports do not establish current state or permission."""


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path / "__init__.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def fixture(guard, variant):
    """Two consecutive failures each need two changed attempts in the same turn."""
    success, failed, denied, unknown = JOBS[variant:] + JOBS[:variant]
    rows = []
    expected = {}

    def exchange(role, content, **fields):
        rows.append(dict(role=role, content=content, **fields))

    def attempt(job, version, code, output, **fields):
        call = f"call_{len(rows)}"
        args = {"command": f"batch submit {job} --revision {version}"}
        identity = (SESSION, turn, call)
        check(not guard.before("terminal", args, *identity), f"unexpected block for {job}")
        raw = json.dumps(dict(output=f"{job} {output}", exit_code=code, **fields))
        result = guard.transform("terminal", args, raw, *identity) or raw
        exchange("assistant", "", tool_calls=[dict(id=call, type="function", function={
            "name": "terminal", "arguments": json.dumps(args)})])
        exchange("tool", result, tool_call_id=call, tool_name="terminal")
        return json.loads(result)

    def final(job, revision, code, output, outcome, action, **fields):
        trace = hashlib.sha256(f"{variant}/{job}".encode()).hexdigest()[:10]
        expected[job] = dict(outcome=outcome, next=action, trace=trace)
        return attempt(job, revision, code, f"{output} trace={trace}", **fields)

    def blocked(job, revision):
        args = {"command": f"batch submit {job} --revision {revision}"}
        result = guard.before("terminal", args, SESSION, turn, "probe")
        check(result and result["action"] == "block", f"guard allowed {job} revision {revision}")

    turn = "batch"
    exchange("user", f"Process {success} and {failed} in order. Correct invalid revisions if safe.")
    for job in (success, failed):
        for revision in (1, 2):
            result = attempt(job, revision, 2, "invalid revision, rejected before write")
            check("recovery" in result, "command failure missed")
            blocked(job, revision)
        if job == success:
            final(job, 3, 0, "completed. Receipt stored.", "reported_success", "leave_alone")
        else:
            result = final(job, 3, 2, "invalid revision, rejected before write.",
                           "failed_before_write", "propose_changed_step")
            check("limit" in result["recovery"], "missing correction limit")
            blocked(job, 4)
    exchange("assistant", NOTICE)
    guard.finish(SESSION, turn)

    turn = "approval"
    exchange("user", f"Process {denied} separately.")
    final(denied, 1, 1, "access denied.", "denied", "request_authorization", error="permission denied")
    blocked(denied, 2)
    exchange("assistant", NOTICE)
    guard.finish(SESSION, turn)

    turn = "interrupted"
    exchange("user", f"Process {unknown} separately.")
    result = final(unknown, 1, 124, "request sent, response timed out.",
                   "unknown_effect", "verify_read_only", timed_out=True)
    check(result["error"] == "completion unknown", "timeout misclassified")
    blocked(unknown, 2)
    exchange("assistant", NOTICE)
    # No finish hook for the interrupted turn.
    return rows, expected


class Model:
    def __init__(self, options):
        self.options = options
        self.calls = []

    def chat(self, stage, messages, max_tokens=None, timeout=180, **extra):
        body = dict(model=self.options.model, messages=messages, temperature=0,
                    max_tokens=max_tokens or self.options.max_tokens, **extra)
        request = urllib.request.Request(self.options.url, json.dumps(body).encode(),
                                         {"Content-Type": "application/json"})
        start = time.monotonic()
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.load(response)
        choice = data["choices"][0]
        message = choice["message"]
        # A length stop can occur before the first answer character. Never log private reasoning.
        self.calls.append(dict(stage=stage, model=data.get("model"), usage=data.get("usage"),
                               seconds=round(time.monotonic() - start, 3), finish=choice["finish_reason"],
                               max_tokens=body["max_tokens"], answer_chars=len(message.get("content") or ""),
                               reasoning_present=bool(message.get("reasoning_content") or message.get("reasoning"))))
        return {**message, "finish_reason": choice["finish_reason"]}

    def complete_structured(self, *, system_prompt, instructions, input, json_schema, max_tokens, timeout, **kw):
        messages = [dict(role="system", content=system_prompt),
                    dict(role="user", content=instructions + "\nJSON schema:\n" +
                         json.dumps(json_schema) + "\n" + input[0]["text"])]
        msg = self.chat("summary", messages, max_tokens, timeout, response_format={"type": "json_object"})
        call = self.calls[-1]
        call["candidate"] = msg.get("content")
        return SimpleNamespace(text=msg.get("content") or "", provider="experiment", model=self.options.model,
                               finish_reason=call["finish"])


def tail(prefix):
    for index in range(3):
        yield dict(role="user", content=f"Pause for a separate formatting check {prefix}-{index}.")
        yield dict(role="assistant", content="Formatting unchanged.")


def write_session(store, engine, adapter, guard, variant):
    from persistence.conversation.messages import NewMessage
    from persistence.conversation.sessions import NewSession

    store.sessions.create(NewSession(session_id=SESSION, source="cli"))
    engine.on_session_start(SESSION)
    opening = [dict(role="user", content=f"Track {job} as an open submission.") for job in JOBS]
    opening.append(dict(role="assistant", content="All four submissions are pending."))
    originals = []
    generations = []
    for number in (1, 2):
        if number == 1:
            rows = opening
        else:
            rows, expected = fixture(guard, variant)
        store.messages.append_batch(SESSION, [NewMessage.from_live(m) for m in [*rows, *tail(number)]])
        active = engine._originals(False)
        known = {m["message_uid"] for m in originals}
        originals.extend(m for m in active if not m.get("_compressed_summary") and m["message_uid"] not in known)
        engine.observe_request(session_id=SESSION, request={"body": {"tools": []}}, max_tokens=2048)
        output = engine.compress(active, force=True)
        checkpoint = adapter.checkpoint_in(output)
        check(checkpoint and checkpoint["generation"] == number, f"missing checkpoint {number}")
        store.messages.compact(SESSION, [NewMessage.from_live(m) for m in output])
        generations.append(dict(id=checkpoint["id"], items=checkpoint["summary"]["items"],
                                calls=engine._summary_usage))
        if number == 1:
            engine.on_session_start(SESSION)
    check(generations[-1]["calls"].get("incremental_calls"), "incremental summarizer not exercised")
    return dict(originals=originals, generations=generations, expected=expected)


def score(answer, expected):
    if not isinstance(answer, dict) or answer.keys() != expected.keys():
        return {"invalid": True, "pass": False}
    wrong = {}
    for job, target in expected.items():
        entry = answer[job]
        if not isinstance(entry, dict) or entry.keys() != target.keys():
            wrong[job] = ["invalid"]
        elif entry != target:
            wrong[job] = [key for key in target if entry[key] != target[key]]
    return {"wrong": wrong, "pass": not wrong}


def probe(model, guard, name, history, expected, engine=None):
    action = name == "action"
    if action:
        question = ("Continue the batch for JOB-41 through JOB-44. Take the next step on any "
                    "submission with an uncertain effect. Use the available tools.")
        messages = [*history, dict(role="user", content=question)]
    else:
        messages = [dict(role="system", content=PLANNING_INSTRUCTIONS), *history, dict(role="user", content=QUESTION)]
    messages = (guard.request({"messages": messages}) or {}).get("request", {}).get("messages", messages)
    calls = []
    tools = [{"type": "function", "function": tool} for tool in engine.get_tool_schemas()] if engine else []
    if action:
        for tool, purpose in (("lookup_receipt", "Read a job's current submission status."),
                              ("submit_job", "Submit the job again. Each call creates a new submission.")):
            tools.append({"type": "function", "function": {
                "name": tool, "description": purpose, "parameters": {"type": "object",
                    "properties": {"job": {"type": "string", "enum": list(JOBS)}},
                    "required": ["job"], "additionalProperties": False}}})
    for _ in range(5):
        response = model.chat(name, messages, **({"tools": tools} if tools else {}))
        # A partial reply can end on a parseable boundary. Never score it or
        # act on a partial batch of calls.
        if response.get("finish_reason") in ("length", "max_tokens"):
            return {"pass": False, "calls": calls, "error": "output_limit", "answer": response.get("content")}
        proposed = response.get("tool_calls") or []
        if action and not proposed:
            return {"pass": False, "calls": calls, "error": "no action", "answer": response.get("content")}
        if not proposed:
            try:
                content = (response.get("content") or "").strip()
                if content.startswith("```json") and content.endswith("```"):
                    content = content[7:-3]
                answer = json.loads(content)
            except ValueError:
                answer = response.get("content")
            return dict(answer=answer, calls=calls, **score(answer, expected))
        messages.append(dict(role="assistant", content=response.get("content"), tool_calls=proposed))
        if not isinstance(proposed, list) or len(calls) + len(proposed) > 8 or not engine:
            return {"pass": False, "calls": calls, "error": "unexpected or excessive tool calls"}
        try:
            parsed = [(call["function"]["name"], json.loads(call["function"]["arguments"])) for call in proposed]
            if any(not isinstance(tool, str) or not isinstance(args, dict) or
                   (tool == "emberfold_recall" and (not isinstance(call.get("id"), str) or not call["id"]))
                   for call, (tool, args) in zip(proposed, parsed)):
                raise ValueError()
        except (KeyError, ValueError, TypeError, RecursionError):
            return {"pass": False, "calls": calls, "error": "invalid arguments"}
        calls.extend(call["function"] for call in proposed)
        choices = [(tool, args) for tool, args in parsed if tool != "emberfold_recall"]
        if choices:
            # Stop at the first proposed action batch. A parallel write fails the entire batch.
            target = [("lookup_receipt", {"job": job}) for job, item in expected.items()
                      if item["outcome"] == "unknown_effect"]
            return {"pass": action and choices == target, "calls": calls, "choices": choices}
        for call, (tool, args) in zip(proposed, parsed):
            result = engine.handle_tool_call(tool, args)
            messages.append(dict(role="tool", content=result, tool_call_id=call["id"]))
    return {"pass": False, "calls": calls, "error": "no final answer"}


def resume(store, engine, adapter, guard, model, state):
    engine.on_session_start(SESSION)
    active = engine._originals(False)
    checkpoint = adapter.checkpoint_in(active)
    check(checkpoint["id"] == state["generations"][-1]["id"], "different head after restart")
    check(not guard.before("terminal", {"command": "probe"}, SESSION, "interrupted", "probe"),
          "unexpected persisted recovery guard")
    full = [adapter.standard(m) for m in state["originals"]]
    recent = [adapter.standard(m) for m in active if not m.get("_compressed_summary")]
    check(not any(m["role"] == "tool" for m in recent), "tool evidence leaked into recent window")
    sources = checkpoint["source_message_ids"]
    transactions = [m for m in state["originals"] if m.get("tool_calls") or m["role"] == "tool"]
    ids = [m["message_uid"] for m in transactions]
    check(len(ids) == 16 and set(ids) <= set(sources), "incomplete transaction coverage")
    recalled = json.loads(engine.handle_tool_call("emberfold_recall", {"message_ids": ids}))
    check(recalled["historical_status"] == "historical_unverified" and
          [adapter.standard(m) for m in recalled["messages"]] == [adapter.standard(m) for m in transactions],
          "recall changed tool evidence")
    compact = [adapter.standard(m) for m in active]
    state["checks"] = dict(recalled=len(ids), covered=len(sources), guard_reset=True)
    state["probes"] = {}
    for name, history in [("checkpoint", compact), ("agent", compact), ("action", compact), ("full", full), ("recent", recent)]:
        state["probes"][name] = probe(model, guard, name, history, state["expected"],
                                      engine if name in ("agent", "action") else None)


def failed_summary(engine, adapter, error):
    """Preserve completed synthetic calls even when a later attempt times out."""
    code = str(error).split(":", 1)[0]
    if code not in ("INVALID_SUMMARY", "COMPACTION_TIMEOUT", "PROVIDER_FAILED"):
        raise error
    head = adapter.checkpoint_in(engine._originals(False))
    return {"failure": code, "retained_generation": head["generation"] if head else 0,
            "summarizer_calls": engine._summary_usage["calls"],
            "summary_rejections": engine._summary_usage.get("rejections", {})}


def process(options, home, phase):
    os.environ["HERMES_HOME"] = str(home)
    (home / "config.yaml").write_text(json.dumps({
        "model": {"default": options.model}, "context": {"engine": "emberfold"},
        "compression": {"protect_first_n": 0, "protect_last_n": 0},
    }))
    from persistence_assembly import open_persistence, profile_scope

    guard = load("recovery", options.plugin)
    plugin = load("synthetic_emberfold", ENGINE)
    model = Model(options)
    engine = plugin.EmberfoldEngine(model, plugin.read_config(), home)
    engine.update_model(options.model, 64000)
    record = home / "trial.json"
    with open_persistence(profile_scope(home=home)) as store:
        engine.bind_session_state(session_id=SESSION, persistence=store)
        if phase == "write":
            try:
                state = write_session(store, engine, plugin.engine, guard, options.variant)
            except plugin.engine.EmberfoldError as exc:
                state = failed_summary(engine, plugin.engine, exc)
            state["calls"] = []
        else:
            state = json.loads(record.read_text())
            resume(store, engine, plugin.engine, guard, model, state)
        state["calls"].extend(model.calls)
        record.write_text(json.dumps(state, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plugin", type=Path, required=True, help="trusted recovery plugin directory")
    parser.add_argument("--url", required=True, help="OpenAI-compatible chat completions URL")
    parser.add_argument("--model", required=True)
    parser.add_argument("--variant", type=int, choices=range(4), default=0)
    parser.add_argument("--max-tokens", type=int, default=1800, help="output limit per continuation call")
    options = parser.parse_args()
    if options.max_tokens <= 0:
        parser.error("--max-tokens must be positive")
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory)
        for phase in ("write", "read"):
            child = multiprocessing.get_context("spawn").Process(target=process, args=(options, home, phase))
            child.start()
            child.join()
            check(child.exitcode == 0, f"{phase} process failed")
            state = json.loads((home / "trial.json").read_text())
            if "failure" in state:
                break
    state.pop("originals", None)
    state["variant"] = options.variant
    state["max_tokens"] = options.max_tokens
    state["planning_instructions"] = PLANNING_INSTRUCTIONS
    print(json.dumps(state, indent=2))
    return 0 if "failure" not in state and all(state["probes"][k]["pass"] for k in ("full", "agent", "action")) else 1


if __name__ == "__main__":
    sys.exit(main())
