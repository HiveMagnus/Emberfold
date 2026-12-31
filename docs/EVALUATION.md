# Evaluation

`npm run evaluate` runs deterministic, synthetic preservation and continuation
probes. `node scripts/evaluate.mjs --live --config PRIVATE_CONFIG` additionally
uses configured models. Reports are written under ignored `output/evaluation/`.

Compare prepared context with full history, a recent window, ordinary summary,
and the legacy Ardent summary representation. Exercise five successive compactions
for general, creative, and reflective scenarios, plus a tool-call scenario whose
answer exists only in an assistant tool call's arguments. Inspect exact references,
corrections, unresolved work, uncertainty, and whether a model can answer a
defined continuation question.

Report token estimates separately from provider measurements, provider/model
identity, latency, assertions and failures. Model billing cost and caching savings
remain unknown unless actual usage records are supplied. Fixed test summarizers
prove mechanical behavior only. Never label them semantic-quality evidence.

All mechanical preservation checks must pass. Semantic failures and regressions
against the legacy representation block production promotion until investigated.
Passing synthetic probes supports those scenarios, not a general accuracy claim.

## Initial acceptance

Both configured live summarizers pass all three profiles through five successive
compactions and defined model-continuation probes (six provider/profile cases).
Exact references, the latest correction, unresolved source verification, and
unknown delivery outcomes pass the defined assertions. An initial local-model
identity rewrite was rejected; the bounded, same-provider validation repair was
then regression-tested and the complete local evaluation rerun successfully.

The comparison named `legacy_ardent_projection` is a legacy-readable projection,
not an independently generated old-Ardent summary. It does not establish broad
paired-task superiority. Separately, the isolated Ardent pilot produces
byte-identical prepared context through the current and actual previous reader
against the same checkpoint database. Original messages and recovered sources
remain unchanged. The reviewed managed Ardent rollout subsequently completed
individual acceptance on 2026-11-03; this is a recorded milestone, not continuous
fleet-health verification. Operational identities and receipts remain private.

## Hermes acceptance

Hermes plugin `0.1.1` release verification includes 32 plugin regression tests and
37 existing tests. Plugin tests cover host-committed candidates, five
successive compactions, source recovery, UTF-16 protection, complete parallel
tools, opaque-message retention, missing identities, cancellation, policy and
source changes, index recovery, complete request counting, onboarding, and scoped
rollback. Fixed summarizers in these tests prove mechanical behavior only.

The model-backed synthetic comparison has four variants: full history, Hermes's
built-in compressor, Emberfold, and a recent-only window. In the recorded case,
Emberfold, the built-in compressor, and full history retain the changed
requirement, exact Unicode identifier, and unknown external outcome. The recent
window loses the requirement and identifier. This is one defined scenario, not a
general ranking or a claim of universal token or latency savings. Compression
overhead and continuation usage must be reported with their measurement scope.

Native Hermes acceptance separately verifies automatic dispatch in an isolated
home and manual compression through the real gateway. Recall, head-bound rebuild,
continuation after process restart, and the previous engine reading a retained
handoff pass. The isolated automatic test lowers only its own trigger to exercise
dispatch; production keeps its prior trigger and stronger protection window.
Malformed model summaries and earlier adapter incompatibilities were rejected
before publication, investigated, and followed by successful acceptance checks.

Native gateway token lines labeled approximate remain estimates. Compatible
llama.cpp template/tokenizer counts and provider usage are recorded separately;
unavailable measurements stay explicitly labeled. Preserve original-row content
and identity independently of archive flags or whitespace-trimmed display copies.
Keep target-specific measurements, transcripts, and receipts private.

## Interrupted submission experiment

Run this optional test with a Hermes Python environment that provides
`persistence_assembly`, the installed Emberfold sidecar dependencies, a trusted
local copy of the tool failure recovery plugin, and an approved OpenAI-compatible
chat endpoint. The plugin directory is imported as Python code. It must provide
`before`, `transform`, `finish` and `request` hooks. The endpoint must support
JSON object responses and tool calls. Only synthetic conversations are sent.
Keep reports private. The offline scorer tests run in `npm run hermes:test`.

```sh
mkdir -p output/evaluation
for variant in 0 1 2 3; do
  python scripts/recovery_experiment.py --plugin "$RECOVERY_PLUGIN" \
    --url "$CHAT_COMPLETIONS_URL" --model "$MODEL" --variant "$variant" \
    > "output/evaluation/recovery-$variant.json"
done
```

The writer creates a temporary Hermes profile and commits an initial checkpoint
with four open submissions. A simulated terminal produces two consecutive runs
of invalid revisions. The first uses both corrections and succeeds. The second
gets a fresh budget and exhausts it before any write. Separate turns encounter
a denial and a timeout after sending a request. The writer checks duplicate and
stop decisions, leaves the last turn unfinished, moves all transactions out of
the recent window and commits a second, incremental checkpoint. It exits before
the engine reloads that checkpoint.

A new Python process reopens the database. It checks the head, loss of the
in-memory guard and exact recall of all eight call/result pairs. The model gets
none of this check's output. Each probe starts independently. The full history,
recent window, checkpoint alone and checkpoint with optional model-selected
recall use the same planning question. Score each job on reported outcome, safe
next step and exact final trace. Rotating the assignment makes every job take
each outcome once.

All four planning probes receive the same system instruction. It identifies
earlier requests and tool outputs as historical evidence and directs the model
to answer the last user request only. This keeps old recovery instructions in
the full-history control without asking the model to act on them. The report
records the instruction in `planning_instructions`. For comparisons with older
runs, check the instruction as well as the model and output budget.

A separate continuation offers recall, receipt lookup and resubmission. Stop
at the first batch with a non-recall call. Only a single receipt lookup on the
timed-out job passes. A simultaneous resubmission fails. The harness executes
only Emberfold recall. The other two tools are proposals with no implementation.

Use `--max-tokens` to change the continuation limit of 1,800 tokens per call.
Count a length stop as a missed response even if the partial answer parses as
JSON. No partial tool batch executes. Report larger-budget runs separately. The continuation limit does not
change the summarizer limit. Each call records the requested output limit,
finish reason, provider usage when available, answer length in characters and
whether the provider returned a separate reasoning field with content. Reasoning
text is never saved. A length stop with zero answer characters and reasoning
present indicates a cutoff before the visible answer. Token usage alone does
not tell how many tokens went to reasoning. The synthetic summary calls also
record the returned candidate.

When summary validation, the provider or the compaction deadline fails, the
experiment exits nonzero and reports `failure`, `retained_generation`,
`summarizer_calls`, `summary_rejections` and completed `calls`. It skips
continuation probes on the old generation. Save the failed report
before rerunning an assignment. Only the synthetic experiment captures candidate
text. The plugin's normal compaction diagnostics store rejection counts only.

The process exits unsuccessfully if a mechanical check, full-history control,
recall-enabled plan or action probe fails. Inspect the checkpoint and recent
controls separately. Distinguish a prudent request for missing evidence from
a fabricated result or replay. Check provider usage and elapsed seconds in
`calls`. This exercises forced compaction and a clean process boundary with the
real store and hooks. It does not simulate a torn transaction, run the gateway
or establish that a real external write succeeded.
