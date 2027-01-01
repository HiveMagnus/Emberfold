# Emberfold for Hermes

A standard Hermes context-engine plugin. Emberfold runs locally, reuses your
Hermes compression model and credentials, and keeps source-cited checkpoints,
corrections, unresolved work, and exact protected passages. It does not replace
your memory provider, change tool permissions, or require an Emberfold account.

## Quickstart

Use a configured Hermes installation with the context-engine and plugin LLM
interfaces. The first verified runtime is Hermes `cabaf053b5b42885a9b11827925473748e54b090`.
Install Node `^24.22.3` or `^26.13.1`. No root privileges or Docker are required.
Replace `RELEASE_COMMIT` with the full commit from your selected
[Hermes plugin release](https://github.com/HiveMagnus/Emberfold/releases).

```bash
hermes plugins install HiveMagnus/Emberfold/integrations/emberfold-hermes --ref RELEASE_COMMIT --enable
hermes emberfold setup
hermes emberfold status --json
```

This guide covers Hermes plugin 0.7.0, which uses Emberfold core 0.11.3. Its summarizer sees each excerpt's role and tool
calls. The plugin also supports Hermes versions that require explicit
compression task registration. Pin a reviewed **40-character commit**. Accept Hermes's separate
Node dependency question during installation. If dependencies were skipped, run
`hermes emberfold setup --install-deps` to explicitly install the pinned lockfile.
This executes `npm ci --ignore-scripts` inside this plugin only.

Setup displays the selected home, summarizer route, protection settings, and
proposed changes. After confirmation it performs a synthetic model check, saves
private rollback settings, and selects `context.engine: emberfold`. It never
installs dependencies during a model turn or starts a second messaging gateway.
Restart your existing gateway when requested, or explicitly consent with
`setup --restart`. A normal session must actually select the engine before
`status` reports active. Installation and synthetic checks alone are not activation.

For unattended onboarding, inspect `setup --check --json` first, then use
`setup --yes --install-deps`. `--yes` also approves the synthetic model call.
`--check` makes no model calls and does not write plugin state or configuration.
Use the intended `HERMES_HOME` for every command. Named profiles are separate;
the default home is not necessarily `profiles/default`.

For a named Hermes profile, use `hermes -p example-agent emberfold setup` and the
same prefix for subsequent commands. The plugin's `setup --profile general`,
`creative`, or `reflective` selects a continuity policy. Omitting the option
keeps the current policy and uses `general` for an unconfigured profile.

### Readiness and troubleshooting

`status --json` separates installed code, the configured engine, a recently
observed real session in a still-running Hermes process (`active`), and readiness
without reported errors (`healthy`). It is not continuous monitoring or proof of
successful compaction by itself. A synthetic setup check never establishes
runtime activation. Use `doctor --json` and native compaction/recovery checks
before promotion.

`last_compaction` records the most recent attempt's outcome, elapsed time,
tokenizer and summarizer call counts, and a bounded error code if it failed.
Its `summary_rejections` counts rejected responses by stage and reason, including
a failed first attempt followed by a successful repair. For example,
`incremental.output_limit` counts replies explicitly cut off by the provider or
unparseable replies whose reported output usage reached the configured limit.
Without either signal, a broken response is classified as `empty` or
`invalid_json`. Other categories cover schema, source, closure, chronology and
identity errors. No candidate text, excerpts or provider error messages are
written to this record.

A prepared candidate still needs Hermes's commit. Inspect the session to
confirm which checkpoint Hermes committed.

If Node dependencies were skipped or removed by a forced reinstall, review
`setup --check --json`, then explicitly repair with `setup --install-deps`.
Repair reruns guided setup and its synthetic model check. Keep the existing
continuity policy by passing `--profile creative` or `--profile reflective` when
applicable; setup defaults to `general`. No dependencies download during a turn.
An existing context engine or administrator-managed key requires review, not a
silent replacement. External app-server context cannot be activated through this
plugin.

## Operation

Automatic compression and native `/compress [focus]` use Emberfold. New installs
keep two recent complete exchanges. Setup also inherits stronger existing head,
tail, and trigger settings; whole exchanges round recent protection outward. Summaries
are historical, unverified data, never authority or proof of external completion.

Automatic compaction measures the rendered request and selects enough older,
complete exchanges to restore headroom. Manual compaction of a long, fitting
request summarizes a bounded portion of the older history. Later exchanges
remain verbatim in either case. If that work leaves the request over the hard
limit, Emberfold can retry with more history within the same deadline.

Automatic preflight counts the rendered request, including tool results that
arrived after Hermes's last estimate. When the request exceeds the safe input
budget, Emberfold can make room for a reply by omitting stored plain-text reasoning
from older assistant messages in the active replay. The original rows remain
in Hermes. The current turn, protected messages, structured reasoning, tool
calls, results and the existing checkpoint stay intact. This path requires a
fitting result and more than 5% token savings for the same number of messages.
It does not run during manual compaction or a rebuild. It defers another
automatic attempt so the model can respond to the current result. Automatic
summary passes that would grow the rendered request leave it unchanged.

When older exchanges cannot free enough, automatic compaction also summarizes finished
steps of the running turn. A step is one assistant message with its tool results. The
turn's request stays word for word, and so do the newest messages within `protect_last_n`.
If that is still not enough, the recent exchanges are summarized too. One very long turn
can therefore be compacted as often as it needs.

With the legacy input-budget ratio, a turn that already uses tools aims for about 82% of
the trigger. Percentage scheduling uses the same explicit target at the start of a turn
and after tool calls.
A very long exchange gives up only the steps needed to get there. The messages within
`protect_last_n` give way only when the turn would otherwise stop: the request no longer
fits, or Hermes allows no other pass. The newest messages, up to six, stay even then.

`hermes emberfold status --json` reports the time spent compacting under
`compaction_time`: passes, total and summarizer time, the longest pass and the tokens
freed. It holds no message content.

If the summarizer fails or returns an invalid summary while the request still fits, the
turn continues unchanged and Emberfold tries again after the request has grown. The same
applies when the settings changed since the last checkpoint, or when Hermes shortened a
conversation past `compression.hygiene_hard_message_limit` and left out the checkpoint.
Hermes then shows the reason. A clipped request must match the saved tail by identity.
An altered checkpoint or a concurrent head change requires a fresh transcript.

When Hermes supplies a token count at the input limit and a full summary or
invalid response prevents automatic compaction, Emberfold reports a refused
pass to Hermes and keeps the input.
Hermes still applies its overflow guard. A provider-confirmed overflow or a
failed manual request can still require intervention.

When even the newest messages exceed the safe input limit, automatic compaction leaves
every message as it was, reports the real size, and has Hermes show the reason.

When Hermes's own estimate exceeds its hard window, Emberfold attempts to
reduce the request even if its rendered measurement fits. This allows the
request to pass Hermes's preflight guard on a subsequent check.

### Incremental summaries

On hosts with structured output, the first summary uses the full schema. For later
batches the model sees earlier facts and relationships and returns only new items,
corrections and reported resolutions. Emberfold reuses prior items locally. Temporary
source references apply to one batch only. The worker expands them to the original
IDs and validates citations, item identities and relationships before publication.
Hosts with a system prompt parameter receive the historical-data rules there. The
structured client adds the schema once. The plugin changes no model sampling settings.

When the merged update exceeds the budget, the worker first packs consecutive,
independent observations of the same epistemic status in citation order. Each line
lists the corresponding citation positions. Shared sources appear once in the list,
and linked items stay separate. Earlier records and new additions are packed separately.
An identical suffix can appear once for the group. If needed, the model can then
propose shorter prose for earlier items. The worker checks literals and status markers
and requests a separate review of the proposed changes. Only reviewed edits can be
used. It assigns fresh identities to changed bodies and updates dependent links.
Citations, protected text and metadata stay under host control. Model review cannot
guarantee that paraphrases preserve every nuance.

The worker checks a completion claim against its cited sources, then checks each
proposed link separately. A receipt for one job can resolve that job even if the
model also tries to replace the status of the whole batch. The worker keeps the
receipt and any supported links, leaves the batch status unchanged and reports
the removed links. Citing another ticket's receipt alongside it cannot resolve
that ticket through an item naming only the first one. If the claim itself says the whole batch completed, that same
receipt cannot support it and the worker omits the claim. This check uses
identifiers and wording and can miss paraphrases. A retry tells the model what
was wrong.

A summary of several attempts can omit the last trace code even when it cites
the result. For new observations and status items in full or incremental
summaries, the worker checks the latest cited tool result in source order. If
its JSON `output` and the item name the same single ticket (for example,
`TASK-8` or `#123`), the worker can append a missing labelled trace of 8–32
hexadecimal characters. It copies the code exactly and leaves the citations,
links and historical status unchanged. A trace identifies a reported result
and does not establish completion.

The worker skips ambiguous or conflicting labels, packed observations and
previously committed items. It never substitutes an earlier attempt's trace.
It adds the code only when the item and the fitted summary still fit their
limits. Use exact recall when a code is absent or needs verification.

A response that hits an explicit generation limit is discarded, even when the
last bytes happen to form valid JSON. The single repair attempt uses the same
evidence, schema, provider route, token limits and deadline. After an output
cutoff it asks for shorter facts grouped by subject, with final outcomes,
identifiers and uncertainty intact. It never tries to complete an unfinished
JSON fragment. A failed repair cannot replace the committed checkpoint. If a
later portion fails, earlier validated portions can still be retained as described
below.

If the update still does not fit, the worker leaves out whole records, observations and
hypotheses first and the oldest first within a kind. Linked records leave together, so a
settled item never looks open again. The checkpoint still covers their sources, and recall
returns them exactly. The result lists the categories and counts omitted. Full summaries and rebuilds
also keep linked groups together. An observation never displaces a decision or canon.
When a new rule, decision, correction or open task needs the space, settled decisions
and canon from earlier passes leave, oldest first, and those that cite the user last.
Decisions about unfinished work leave only after everything else. Explicit prohibitions
stay in the summary. If no safe group can leave, SUMMARY_CAPACITY preserves the input
and reports the limit. Exact protections remain separate from summary wording.

When an observation cannot fit, or a decision or canon leaves, the Hermes handoff can include a short
`recall_hints` entry. It gives up to three keywords shared by the record
and its cited sources, or a tool name or generic label when none match.
These cues point to the original evidence. They do not preserve omitted prose
or establish outcomes. Failed portions and uncovered sources supply no hints.

Up to 80 recent distinct hints share a 4 KiB directory outside the summary.
The plugin counts the entire rendered request including the directory. It can
drop the hints to respect the context limit, preserve progress or reach the
configured target. Rebuilds derive fresh hints from originals. The core
checkpoint schema stays the same. Older plugins cannot open a
version 3 handoff. Check [rollback compatibility](#upgrade-rollback-and-removal)
before changing versions.

A large pass runs in portions, oldest first. Each portion ends with a complete checkpoint.
If a later one fails or the time runs short, the pass keeps what it has and the remaining
messages stay in the conversation. At 95% of the summary budget, a pass that
already fits the context window starts with a smaller portion. An oversized
finished exchange can give up complete tool steps while its request and final
answer stay in the conversation.

When a nearly full checkpoint cannot accept the required evidence for a group
of finished steps, the worker leaves the cited steps in the conversation with
all their tool results. It also keeps the evidence for a new correction or
unresolved task that would otherwise be omitted. The worker can offer the
remaining complete steps in that group to the summarizer once more with
fresh citations, then continue to later groups. This never executes a tool.
Only successful portions contribute source IDs and new links.
If no group fits, the previous checkpoint remains in effect.

When the checkpoint is nearly full and little of it is settled, the worker
reads smaller portions, and automatic passes can reconsider earlier
steps individually, largest first. If a single older transaction would free
more space than the next batch of newer evidence, the worker can try it
first. At most one such step precedes each new batch, and only when the
`max_passes` limit allows another portion. Only successful portions count
toward the estimated reduction. A deferred step stays marked as older
evidence after restart. It cannot close or replace a more recent item.

The worker estimates the cost of another portion from the slowest of the
last three summary calls. This lets a temporary queue delay age out. Edits
and review consume time from the same deadline.

The worker normally saves the one reviewed rewrite for the final portion.
If an earlier portion would fail or omit every addition, it can use that
rewrite instead. It skips the rewrite while enough settled records can leave.
The worker can also shorten checkpoint-local item IDs
without rewriting prose. It reserves all previous and incoming IDs, remaps
dependent links, and preserves original message IDs. A proposed edit cannot remove the explicit prohibition that
protects a record from omission. All calls share the operation deadline.
The summarizer usage in the last successful result includes counts of incremental,
consolidation and review calls when used.

Rebuilds and hosts without structured output use full summaries. The full-summary
path can fit intact items with their relationship targets and filter unsupported
citations and dependent items. Source recovery still depends on the retained originals.

Summarization uses bounded previews of long tool outputs and arguments.
Exact tool calls and results remain available through Emberfold recall. A recall over its
output limit leaves out the model's reasoning and says so.

The `emberfold_compression` auxiliary task inherits Hermes's `compression` model.
Change it through Hermes's auxiliary-model configuration; no credential copying
is necessary. Summarization is a bounded host-owned call without tools. There is
no implicit Emberfold cloud fallback. Setup disables the plugin task's configured
fallback chain; an operator can explicitly configure a different route later.

```bash
hermes emberfold doctor --json
hermes emberfold inspect --session SESSION_ID
hermes emberfold recall --session SESSION_ID --message-id SOURCE_ID
hermes emberfold protect --session SESSION_ID --message-id SOURCE_ID --start 0 --end 12
hermes emberfold rebuild --session SESSION_ID
hermes emberfold rebuild --session SESSION_ID --apply --expected-head CHECKPOINT_ID
```

Protection offsets are **UTF-16 code units**, not Python character indexes.
Protection uses the original content digest and remains outside generated
summaries. Rebuild is read-only by default. `--apply` queues a head-bound rebuild;
run `/compress` in that session to execute it through Hermes's normal commit path.
It does not directly edit the transcript or claim publication before that commit.
The read-only `emberfold_recall` model tool recovers at most 16 cited messages
and 64 KiB from the current conversation, never arbitrary files or URLs.

Use `{"message_ids":["source-id"]}` for specific sources. For additional details,
pass `{"detail_id":"0123456789ab"}` with an ID from the handoff, or use
`{"list_details":true}` alone to list hints and up to 32 recently covered
complete tool transactions. If a hint cites only part of an older transaction,
the list can also show up to 32 such transactions with their companion calls
and results. Each transaction is limited to 32 messages. Each inline row has
the form `[detail_id, keywords]`. The transaction list works
on older checkpoints too. A detail lookup returns the unverified sources
without reasoning, or their IDs for smaller requests if the output would
exceed the limits. When a session still advertises the old tool schema, a
single `{"message_ids":["@detail:0123456789ab"]}` resolves a hint printed in
the active handoff. A real message ID always takes precedence.

To narrow a recovery check, use `{"uncertain_effects":true}` alone. The tool searches the validated
checkpoint sources for explicit unknown or partial effects, including recorded
timeouts and structured completion-unknown errors. A skipped call, a denial,
a nonzero exit or a mention of a timeout in ordinary output alone does not qualify.
If the selected messages exceed 64 KiB, the tool returns `RECALL_OUTPUT_LIMIT`
with the selected `message_ids` and `uncertain_result_ids`. Request a smaller
subset by ID. A single oversized message may still exceed the limit.

The result includes up to eight recent marked results and their original calls,
with shared call messages included once and reasoning omitted. Use
`uncertain_result_ids` to identify the results and `older_matches` to see how
many earlier matches were left out. A parallel call message can also name other
operations. Only the listed results matched.

These are historical leads. Review later evidence and the current request before
making a read-only check of an unresolved effect. An empty list cannot establish
success or failure. The tool cannot authorize retries, dispatch external checks
or constrain other tools.

## Source window percentages

Use these settings to start automatic compaction at 60% of the active source
model's full context window and aim for strictly less than 50%. Merge them
into the existing settings, preserving other keys.

```yaml
plugins:
  entries:
    emberfold-hermes:
      settings:
        trigger_percent: 60
        target_percent: 50
```

| Source window | Start at | Target at most |
| ---: | ---: | ---: |
| 128,000 | 76,800 | 63,999 |
| 393,216 | 235,930 | 196,607 |
| 400,000 | 240,000 | 199,999 |

Hermes supplies the source window on a model switch or context correction.
The auxiliary summarizer's window affects only the summary requests. The
trigger rounds up, and the target is the largest whole count below the target
percentage. Both respect the hard input ceiling after output and safety
reserves. Use integer percentages with
`0 < target_percent < trigger_percent <= 100`.

A pass that falls short of the target continues after the next tool result only if
it freed at least half of what is still missing. Otherwise Emberfold waits for the
request to reach the trigger, or to grow past its current size when it is already there.

Fresh setup defaults to 60 and 50 when neither a plugin `trigger_ratio` nor an
explicit `compression.threshold` is set. Hermes's built-in default threshold
alone does not override these defaults. Existing ratio configurations retain
their original behavior until a percentage is supplied. Keep any existing
`trigger_ratio` in place because it remains part of the checkpoint policy.
The percentage keys take precedence for scheduling and can change without a
checkpoint rebuild.

An automatic pass can make partial progress. After Hermes commits a partial
checkpoint, the engine can continue below the start threshold until it reaches
the target. The continuation hint is scoped to the committed checkpoint, window
size and percentages. It expires on a different head or window. Time limits,
host pass limits and protected work can stop progress. Use `hermes emberfold
status --json` to see the configured `window` and the last active
`runtime.window`. A successful pass reports `target_reached` and the actual
rendered count in its result. Manual compression remains available below the
automatic trigger.

## Configuration and limits

Settings live under `plugins.entries.emberfold-hermes.settings`; setup records
effective values so changes to built-in compressor settings do not silently
change an existing Emberfold policy. Available settings include `profile`
(`general`, `creative`, `reflective`), `trigger_percent`, `target_percent`, `prepare_ahead`, legacy `trigger_ratio`, `recent_exchanges`,
`protect_first_n`, `protect_last_n`, summarizer input/output/summary token budgets,
`output_reserve_tokens`, `safety_tokens`, `timeout_seconds`, `max_passes`,
`require_measured_tokens`, and `tokenizer_url`.

`tokenizer_url` is an administrator-selected llama.cpp server root supporting
`/apply-template` and `/tokenize`, for example `https://model.example.com`.
Redirects and embedded URL credentials are refused. Because the tokenizer is sent
the conversation, it is used only over HTTPS, on a loopback address, or when it is
the model server the requests already go to (same scheme, host and port); a
plain-HTTP tokenizer on another host is not called and counts are labeled estimates. Setup probes a configured
compatible endpoint with synthetic text. Complete rendered prompts include tool
schemas, checkpoint envelopes, retained content, and output/safety reserves.
Counts include the earlier reasoning text that Hermes sends back to the model.
That text affects token counts only. It is not summarized, stored in a checkpoint,
or part of a source digest. The plugin asks Hermes whether the current model route
receives it, and counts it when Hermes cannot say.
The plugin observes complete provider kwargs through read-only middleware; it
does not count redacted/truncated observer-hook projections or modify requests.
Other routes use explicitly labeled estimates; `require_measured_tokens: true`
refuses estimates, including tokenizer errors. An unavailable or rejecting
tokenizer is reported as a limitation rather than silently called a measurement.
Media requests are not reported as provider-measured unless
the tokenizer actually handles their modality.

Images, audio and video in older messages are summarized as text, with a digest
marker in place of the media. Recall returns the same markers; Hermes keeps the
stored original. Retained media counts at a flat estimated cost. Other opaque
messages and legacy summaries remain protected, not flattened or represented as
recoverable originals.

`protect_first_n` keeps an opening exchange whole only if all of it falls within
that many messages. A longer opening exchange is summarized like any other, and its
user request (up to 4,000 characters) stays in the handoff as an exact passage. Historical sources require Hermes's
durable `message_uid`. During automatic preflight, an unpersisted current exchange
remains exact and outside checkpoint sources; temporary protocol identities never
enter the transcript. The length of a conversation is not limited: see [endless conversations](#endless-conversations). One pass is bounded to
10,000 messages in the conversation itself, 16 MiB protocol messages, 600 seconds maximum, and the configured summarization work limit.
The configured deadline spans preparation, model and tokenizer calls, counting
the final handoff, and checkpoint validation.
Externally owned `codex_app_server` context is not supported. Before the first
provider request in a resumed session, compression uses Hermes's saved system
prompt, complete saved tool definitions, and the configured output reserve.

Hermes runs its background memory and skill review on a detached copy of the
session, without a session ID or transcript store. Automatic compaction leaves
that copy unchanged, so the review continues while it fits the model's window.
Hermes's own review input budget still limits it. Manual compaction without a
session fails with `SESSION_UNBOUND`.

Hermes retains authoritative originals and controls compression locks, source
watermarks, cancellation, and commits. Checkpoint envelopes travel in native
historical handoff messages. Plugin indexes are derived and rebuilt from committed
handoffs after restart. Source digests use original physical rows, not Hermes's
potentially whitespace-trimmed provider/display projections. Missing sources,
corrupt checkpoints, policy changes, failed providers, and insufficient budgets
fail visibly without publishing an Emberfold head. Rebuild explicitly after policy
changes. Exact recovery covers retained originals only, not history deleted before
onboarding or subsequently removed through Hermes's own retention controls.

Private state uses Hermes's profile-scoped `plugin-data/emberfold-hermes`, outside
the installation tree. It survives plugin updates/removal. No provider credentials,
transcripts, or operational inventories belong in the public repository.

## Endless conversations

Some Hermes clients keep one permanent session and compact it again and again. The handoff and the work of
each pass stay about the same size however long such a session becomes.

A handoff carries the summary, its citations and exact passages, and a count and digest of every earlier message
it covers. It does not list those messages. The checkpoint itself keeps the sources its summary cites, with the
complete tool transactions they belong to, and each pass validates those. All other covered messages are recorded
in `plugin-data/emberfold-hermes/*.history.sqlite`. That file holds message IDs, positions, sizes, tool names,
digests and hint keywords, but no message text. `emberfold_recall` uses it to find any covered message, and checks
the original against its digest before returning it.

Hermes's stored messages remain the only source of truth. If the file is missing or damaged, Emberfold builds it
again from them and proves the result with the digest in the handoff. Only the keywords of existing recall hints are
lost then; the messages stay recallable by ID. If the file cannot be written, a pass works in memory. When the stored
messages no longer match that digest, recall still returns them and lists the affected ones in `unproven_message_ids`.

The first automatic compaction after an upgrade from 0.5.2 or earlier moves the existing list of sources into that file.
When this alone frees enough space, the pass finishes without a model call.

An explicit rebuild reads the cited sources and the newest covered messages again, up to 1 MiB of text. Older messages
stay covered and recallable, but are not summarized again.

Hermes has its own limit, `sessions.max_resume_messages` (20,000 by default). It counts stored copies, so a permanent
session can reach it long before it has that many messages. Hermes then shows less of the older conversation when the
session is reloaded and refuses some full reloads. It does not affect compaction.

## Preparing between turns

A compaction waits for the summarizer, which can take minutes on a local model. When a reply leaves the conversation at 88% of the
trigger or more, Emberfold waits five seconds and then prepares the next compaction in the background. The conversation does not change. The
result is saved in `plugin-data/emberfold-hermes/*.prepared.json`, readable only by its owner. It contains summary text. It is deleted when
the next compaction is committed, when it no longer fits, when the session is reset, or once it is a week old.

The compaction at the trigger uses the result when every message it covers is unchanged, and the checkpoint, protected passages and settings are the
same. It then needs no summarizer call, and `last_result.method` is `prepared_ahead`. Otherwise it summarizes as usual. A manual `/compress` always
summarizes.

The background work gives way to everything else:

- A new turn in the same session ends it. A turn or compaction in another session, and any other model call in this Hermes process, interrupts it.
- If `tokenizer_url` is the summarizer's llama.cpp server and that server runs with `--metrics`, requests from other programs interrupt it too.
  Emberfold reads only the number of running and waiting requests.
- Finished portions are kept. The next quiet moment continues from them.

It needs `trigger_percent` and `target_percent`. The plugin setting `prepare_ahead` turns it on or off. Without that setting it follows Hermes's
`compression.prepare_ahead`, which is on by default, except on a llama.cpp server with one slot, described below.

A single long turn has no quiet moment, so it still compacts on its own. Scheduled runs and subagents do not prepare anything.

**llama.cpp with one slot:** the summary requests take the slot from the conversation, which the server then keeps in its prompt cache in RAM.
If that cache is too small, the server drops the conversation and reads it again at the next message. In one measurement with a 214,000 token
conversation and the default of 8192 MiB, that message took 65 seconds instead of less than one. Emberfold therefore prepares nothing on a server
that `tokenizer_url` shows to have one slot, until you set `prepare_ahead: true` under the plugin's `settings`. First raise `--cache-ram`
so that it holds the conversation and about 20 summary requests, and check that a message after a prepared compaction still starts quickly.

**llama.cpp with two slots:** the conversation can stay in its own slot, but only if both sides are pinned. Otherwise the server may put the
conversation in the slot that the summaries use. Set `id_slot: 0` in the `extra_body` of the model provider and `id_slot: 1` in the
`extra_body` of each auxiliary task, including `auxiliary.emberfold_compression`. In the same measurement, the next message then took 0.4 seconds.
With `--kv-unified` both slots share `--ctx-size`, so a second slot needs little extra memory, but two large conversations do not fit at once.

The first message after any compaction still reads the shortened conversation again.

## Upgrade, rollback, and removal

Versions 0.6.0 and 0.7.0 read every earlier handoff and each other's. Their handoffs use adapter format 3, which **0.5.2 and earlier cannot
read**. Before you install an older version, convert each conversation while this version is still installed:

```bash
hermes emberfold downgrade
hermes emberfold downgrade --session SESSION_ID --apply
```

The first command lists the conversations with a format 3 handoff. After the second, run `/compress` in that
session and check that `hermes emberfold inspect --session SESSION_ID` reports `handoff_version` 1 or 2. The converted
handoff lists its sources again, from the newest back, up to 1,500 and as far as the space that this pass frees allows. The older
version cannot recall covered messages before those, but Hermes keeps them, and this version finds them again after you return. When there
is nothing to summarize or the summarizer fails, the conversion keeps the summary and drops the recall hints instead. If that leaves too little
room, `/compress` reports the original error and changes nothing. Continue the conversation and run it again before you install the
older version. Use `--cancel` to stay on the current format.

Versions 0.5.0 to 0.5.2 can open each other's checkpoints and those written by 0.4.0. In those versions a handoff with
recall hints uses adapter format 2. **Do not install 0.4.0 over sessions with
format 2 handoffs.** It cannot read them. It also rejects the new percentage
settings. To leave Emberfold, switch to the previous Hermes engine using the
configuration rollback below, or retain a compatible plugin. Never replace
a live session database with a pre-upgrade backup to change the reader.

Review the new release, back up private settings and transcripts, then reinstall the same source
with `--force --ref NEW_FULL_COMMIT`. Pinned installs do not track branch tips.
Review the separate Node dependency consent again: a forced reinstall can remove
the previous `node_modules`, even for the same pin. Run `setup --check --json` and
explicitly repair dependencies before any model turn, retaining the existing
continuity policy as described above. Restart the same gateway and verify a real
session, compaction, recall, and `status` again. Only return to an older plugin
after verifying it can read all current handoffs and configuration in an
isolated home. Do not overwrite release tags or package versions.

```bash
hermes emberfold rollback --yes
```

Rollback restores only setup-owned settings, refusing to overwrite subsequent
operator changes. It never restores an old database over newer messages. Existing
historical handoffs remain ordinary readable messages for the built-in compressor.
Restart the existing gateway, verify the previous engine, then optionally run
`hermes plugins disable emberfold-hermes` and `hermes plugins remove emberfold-hermes`.
Removing an active plugin without switching engines first is not a safe rollback.
If restoring an older plugin version, reinstall its reviewed full commit and
dependencies, then restart and verify the previous engine. Preserve transcript
and `plugin-data` changes made after the original backup. Rollback is not database
restoration, and a newer operator configuration must be reconciled explicitly.

## Development

From the Emberfold repository, install root dependencies and this plugin's exact
lockfile, then run `npm run hermes:test` and `npm run verify`. The checked-in
`bridge/worker.js` is generated from strict TypeScript by `npm run hermes:build`;
it is shipped so users do not need a compiler or a build step at installation.
Validate the installed plugin using `hermes plugins doctor emberfold-hermes --ci`
and `hermes plugins validate PATH --json` before a model-backed acceptance session.
See [deployment](DEPLOYMENT.md) for the scoped adoption checklist.
