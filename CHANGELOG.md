# Changelog

## Hermes Plugin 0.7.0

- The next compaction is prepared between turns. After a reply near the trigger, Emberfold writes the next summary while nobody waits for it and leaves the conversation as it is. The compaction at the trigger then only has to check and publish it. If the prepared result is missing, out of date or too small, the pass summarizes as before.
- A new message takes the model back at once. Other model work in Hermes, and waiting requests that a llama.cpp server reports, interrupt the preparation too. Finished portions are kept, and the next quiet moment continues from them.
- The new setting `prepare_ahead` turns this on or off. Without it, Hermes's own switch `compression.prepare_ahead` applies, which is on by default. It needs percentage limits and a Hermes version that can cancel an auxiliary model call.
- On a llama.cpp server with one slot it stays off until `prepare_ahead` is set, because the summary requests can push the conversation out of a small prompt cache. See [preparing between turns](integrations/emberfold-hermes/README.md#preparing-between-turns).
- The limits, the checkpoint and handoff formats and the core (0.11.3) are unchanged. Version 0.6.0 can read sessions compacted by 0.7.0.

## Hermes Plugin 0.6.0

- A conversation can be compacted without end. The handoff used to list the ID of every message it ever covered. In a long session that list became the largest part of the context and grew with each pass. The handoff now carries a count and a digest instead, and its size no longer depends on the length of the conversation.
- Each pass reads and validates only the messages the summary cites and those still in the conversation. The limit of 10,000 source messages and the growth toward the 16 MiB protocol limit no longer apply to stored history.
- Recall still returns any covered message exactly. A local index without message text finds it, and its digest is checked before it is returned. A lost or damaged index is rebuilt from Hermes's stored messages.
- The first automatic pass on an existing session moves its list into the index. It finishes in seconds, without a model call, when that frees enough space.
- An explicit rebuild reads at most 1 MiB of earlier text, newest first. Older messages stay covered.
- `list_details` no longer returns positions in the list of sources.
- New handoffs use adapter format 3. Version 0.6.0 reads all earlier formats, but **0.5.2 and earlier cannot read format 3**. `hermes emberfold downgrade` converts a conversation back first. See the [upgrade and rollback guide](integrations/emberfold-hermes/README.md#upgrade-rollback-and-removal).
- The summary limit, the settings and the core (0.11.3) are unchanged.

## Hermes Plugin 0.5.2

- Long sessions keep compacting. Hermes stores every retained message again at each compaction, and Emberfold counted those copies toward its limit of 10,000 source rows. A session with far fewer messages could reach the limit, after which every pass failed with `SOURCE_LIMIT` and ended the turn. The limit now counts different messages. The first stored copy stays the source, as before.
- A session that does exceed the source limit, or the 16 MiB protocol limit, no longer ends a turn that still fits the window. Hermes shows the reason and the conversation continues unchanged.
- The summary limit, the settings and the checkpoint and handoff formats are unchanged. Version 0.5.1 can read sessions compacted by 0.5.2 until they reach its row limit.

## Hermes Plugin 0.5.1

- A full summary can take in new work again. Settled decisions and canon from earlier passes used to stay for good, so a long session could fill its summary with them. Later steps then stayed in the conversation word for word, and each pass took minutes to free little. Now the oldest settled records leave when a new rule, decision, correction or open task needs the space, and those that cite the user leave last. Prohibitions stay. An observation never displaces a decision. The originals stay recallable, with a recall hint.
- A pass on a full summary reads portions of the usual size when enough of the summary is settled, instead of many small ones, and skips the slow rewrite of older records.
- A pass that frees too little to approach the target no longer starts another one after the next tool result. Emberfold waits for the request to grow.
- The summary limit, the settings and the checkpoint and handoff formats are unchanged. Version 0.5.0 can read sessions compacted by 0.5.1.

## Hermes Plugin 0.5.0

- New setups without an explicit threshold start automatic compaction at 60%
  of the active source window and aim below 50%. Both percentages follow
  model switches. Existing ratio schedules and continuity profiles survive upgrades.
- When an automatic request exceeds the safe input budget, Emberfold can
  omit earlier assistant reasoning from replay while preserving originals,
  tool evidence, protected messages and the checkpoint. The measured request
  can trigger recovery even when Hermes has an older estimate.
- Process large exchanges in smaller portions. Keep complete tool steps in
  the conversation when their corrections or unresolved work cannot fit,
  and preserve their order relative to newer evidence across restarts.
  A slow call ages out of the time estimate after three more summary calls.
- Make room for evidence with reviewed shortening, shorter local item IDs
  and whole-group omissions. Avoid publishing an automatic handoff that
  would grow the request. Strict token counting covers the final rendering.
- Find omitted observations with bounded keyword hints. Use
  `emberfold_recall` with `list_details` or a `detail_id` to recover exact
  sources and related tool transactions. Historical evidence remains unverified.
- The core remains at 0.11.3. Existing Hermes handoffs are readable.
  Handoffs with hints use adapter format 2 and require a compatible reader.
  See the [upgrade and rollback guide](integrations/emberfold-hermes/README.md#upgrade-rollback-and-removal)
  before changing versions.

## Hermes Plugin 0.4.0

- Use `emberfold_recall` with `uncertain_effects: true` to locate marked tool
  attempts after compaction. Oversized selections return source IDs for
  narrower reads. Historical evidence grants no permission to replay a write.
- Keep supported completion evidence when a proposed link is unsupported.
  Check the named task on each closure link, even when several receipts are cited.
- Restore a missing trace code from an unambiguous cited result when space
  permits. Preserve trace codes during consolidation.
- Distinguish output cutoffs, malformed responses and evidence failures in
  content-free diagnostics. Use a shorter repair prompt after a cutoff within
  the existing budget and retry limit.
- Existing checkpoints need no migration. The core dependency remains 0.11.3.
  Operation enforcement belongs to the separate Hermes recovery plugin.

## Hermes Plugin 0.3.3 - 2026-12-30

- Hermes checks task-specific closure evidence, keeps related records together
  under budget pressure and reports capacity limits and omitted categories.
- Preserve completed portions after optional provider response errors and
  distinguish clipped tails from changed checkpoint projections.

## Hermes Plugin 0.3.2 - 2026-12-30

- Keep the supported items of an incremental summary when one item is not supported.
  Previously a single unproven resolution rejected the whole update, and the same
  rejection could repeat on every later pass. Unsupported links are removed, and
  earlier items stay as they were. A retry now tells the model what was wrong.
- Continue when a full summary cannot be reworded to fit. The least important and
  oldest records are left out first, and recall still returns their exact sources.
- Compact large requests in portions and keep the finished ones when a later portion
  fails or the time runs short.
- Let a turn that still fits continue when Hermes leaves the checkpoint out of a
  shortened conversation or the settings have changed, and show the reason.
- The checkpoint format and policy digest are unchanged. Existing sessions need no migration.

## Hermes Plugin 0.3.1 - 2026-12-29

- Resume checkpoints when Hermes removes memory-context markers during transcript
  loading. Match the exact host projection and stable message identity, validate
  the original committed checkpoint, and count the text the model receives.
  Existing sessions need no migration.

## Hermes Plugin 0.3.0 - 2026-12-29

- On Hermes hosts with structured output, update existing summaries with new evidence.
  Emberfold carries forward unchanged items and expands short, temporary citations
  to the original message IDs before validation.
- Check the whole update against the summary budget. Pack independent observations
  without discarding text. If more space is needed, verify proposed shorter versions of
  earlier items before accepting them. Refuse updates that still cannot fit.
- Keep the checkpoint format, policy digest and exact Emberfold 0.11.3 dependency.
  Existing sessions need no migration. Rebuilds still read the original sources.

## Hermes Plugin 0.2.11 - 2026-12-29

- Count the tool results and messages Hermes sends when they differ from the stored
  originals. Keep the originals for summaries, checkpoint validation and exact recall.
- Include the checkpoint and projected messages in fallback estimates when no tokenizer
  is available. Preserve the measured input size when automatic compaction cannot fit.
- Recover from corrupted timing counters without interrupting compaction.

## Hermes Plugin 0.2.10 - 2026-12-28

- Compact a long turn to about 82% of the trigger instead of just under it, so it pauses less often.
  The newest messages within `protect_last_n` stay exact unless the turn would otherwise stop.
- Report the time spent compacting in `hermes emberfold status --json`: passes, total and summarizer time,
  the longest pass and the tokens freed.
- Keep a rebuilt checkpoint complete. After part of a running turn was summarized, `rebuild`
  dropped those steps from the checkpoint and the conversation. Hermes still stores the originals.
- Refuse a new checkpoint that would lose sources of the previous one, and keep the rebuild queued.
- Report the size of the messages actually returned. When the newest tool results alone exceeded the limit,
  the plugin returned the request unchanged and reported the size of a shortened copy. It now reports the
  real size and tells Hermes why it could not compact.
- Keep the turn going when a compaction cannot free enough. An error used to end it in Hermes. The messages
  stay as they were, and Hermes shows the reason.
- Count replayed reasoning correctly after part of a turn was summarized. Equal replies could get each
  other's reasoning. A pass that could not reach the summarizer reported the count of an earlier pass.
- Keep the valid items of a partly invalid summary in automatic compaction too. One bad citation used to
  discard the pass after the wait.
- Recall a message whose reasoning alone exceeds the output limit. The result leaves out the reasoning.

## Hermes Plugin 0.2.9 - 2026-12-28

- Compact a long turn while it is still running. Only finished exchanges could be summarized,
  so one turn with many tool calls could fill the window. Its finished steps are now summarized when older
  exchanges are not enough. The request and the newest steps stay exact.
- Report progress to Hermes. Hermes allows three automatic passes per turn and gives them back after
  a pass that made progress. The plugin never reported any, so the fourth compaction in a turn was refused
  with `attempts_exhausted:3`.
- After an unchanged pass, wait for the request to grow before trying again. A summarizer that
  fails or times out no longer ends a turn that still fits.

## Hermes Plugin 0.2.8 - 2026-12-27

- Report the whole prompt as the context in use. Only its uncached part was
  counted, so `/context` and the context gauge showed a few hundred tokens for a nearly full session and
  changed with every cache hit. Hermes's size check before a turn uses the same value.

## Hermes Plugin 0.2.7 - 2026-12-27

- Store exact passages in the checkpoint message itself. They were a separate assistant
  message, which Hermes joined to the checkpoint when it loaded the session. Every later compaction then
  failed with `CHECKPOINT_INVALID`. Sessions saved that way work again.
- Summarize a long opening exchange. `protect_first_n` used to keep the whole exchange,
  including all its tool output, for the life of the session. Its user request is still kept exactly.
- Summarize older messages that contain images, audio or video, using a digest marker
  instead of the media. They used to pin their whole exchange, and their encoded data inflated estimates.
- Count the whole checkpoint message when deciding whether to compact again. Only its
  summary was counted, so a session just over the trigger could be returned unchanged until Hermes
  stopped asking for that turn. Requests within 3% of the trigger are now compacted when Hermes asks.
- Let Hermes's background memory and skill review finish when it
  reaches the compaction trigger. The review runs on a detached copy of the session,
  and compaction failed there with `SESSION_UNBOUND`. The plugin now leaves the
  copy's messages unchanged and never reads or writes the parent session. Manual
  compaction without a session still fails with that error.

## Hermes Plugin 0.2.6 - 2026-12-27

- Count the earlier reasoning text that Hermes sends back to the model. Automatic
  compaction previously left it out, measured long reasoning-heavy sessions as below the trigger,
  and returned them unchanged. Existing checkpoints and settings stay valid.

## Hermes Plugin 0.2.5 - 2026-12-22

- Keep grounded items and their relationship targets together while fitting
  summaries to the checkpoint budget. Bound previews of long tool messages
  and preserve exact source text for recall.
- Pin the worker to Emberfold 0.11.3.

## [0.11.3] - 2026-12-22

- Use HiveCommon 0.14.0 for the HTTP service and the patched Hive Node.js
  runtime image. The core, service and CLI remain versioned together.
  The checkpoint format is unchanged.

## Hermes Plugin 0.2.4 - 2026-12-19

- Pin Emberfold core 0.11.2. Verify checkpoint continuity and exact source recovery with the previous 0.8.1 reader.
- Document the Ardent and Hermes compatibility and deployment checks for each core release.

## Hermes Plugin 0.2.3 - 2026-12-19

- Recover cold manual compaction from Hermes's session binding and committed transcript.
- Share one deadline across preparation, model and tokenizer calls, and checkpoint validation.
- Bound automatic and manual compaction on long requests. Preserve later exchanges verbatim and recover when Hermes's hard-window guard would block a turn.
- Retry invalid summaries against the original evidence and report the latest attempt without recording conversation text.
- Keep the exact Emberfold 0.8.1 dependency and the existing checkpoint format.

## [0.11.2] - 2026-12-19

- Reduce repeated serialization during deterministic context fitting and reuse source indexes during checkpoint validation.
- Ship the service with the Node.js 26.15.1 runtime.

## Hermes Plugin 0.2.2 - 2026-12-19

- Accept Hermes tool calls with provider replay metadata during compaction while preserving the original messages for replay and recall.
- Use Hermes’s saved system prompt and tool definitions for preflight compaction when resuming a conversation before its first provider request.
- Check the compaction threshold against the rendered request before automatically summarizing. Use structured summaries when Hermes supports them, and keep a fitting request intact if automatic summarization fails validation.
- Keep the exact Emberfold 0.8.1 dependency and the existing checkpoint format.

## [0.11.1] - 2026-12-16

- Update the HTTP service to HiveCommon 0.13.0. The library, CLI and service remain versioned together.

## [0.11.0] - 2026-12-13

- Review targeted current and historical evidence within a shared token budget.

## [0.10.0] - 2026-12-13

- Add optional revision evidence selection with scoped citations, source validation and an explicit token budget.

## [0.9.0] - 2026-12-11

- Rebuilds the suite container images with Node.js 26.15.0.
- Adds the suite audit export, `GET /v1/audit/export` (HiveAuditRecord v1), for Cindertrace's
  collector: Oathweave service tokens with `emberfold:audit:read` only. It records each start's
  configuration digest, API use by caller and refused credentials, in memory (newest 10,000
  records, reset at every start). A cursor that would skip records lost to a restart or to
  the 10,000-record limit gets `410 CURSOR_EXPIRED` with a cursor that resumes at the oldest retained record. Without
  `oathweave` configured nothing changes: the path is `404` and nothing is recorded. See [Operations](docs/OPERATIONS.md#suite-audit-export).

## [0.8.1] - 2026-12-04

- Checkpoint hosts can read just the uncovered exchange tail and reuse source validation while their storage proves the checkpoint and its source are unchanged.

- Keep context preparation and prompt fitting responsive for long histories and large tool backlogs. Complete transactions retain their original ordering and token accounting.

## [0.8.0] - 2026-12-03

### Upgrade notes

- **`emberfold serve` refuses a non-loopback `host` unless told otherwise.** With
  `"host": "0.0.0.0"` in the service configuration, start it with `--allow-non-loopback` or
  set `EMBERFOLD_ALLOW_NON_LOOPBACK=true`; otherwise it exits with `BIND_REFUSED` and says
  why. The container image sets the variable itself, so the image, the Hive suite and
  `npm run deploy` need no change (inside a container the published port decides who can
  reach the service). Only a service started outside the image with a non-loopback host needs
  the flag or the variable. A loopback host (`127.0.0.1`, `::1`, the default) is unaffected.
- **Summarizer token options have upper limits.** A policy's `summary_max_tokens` and
  `summarizer_output_tokens` may be at most 65536 and `summarizer_input_tokens` at most
  2097152; a larger value is refused as an invalid request (`400` from the service). The
  defaults (4000, 4000, 16000) and the lower limits are unchanged. `contracts/` carries the
  new maxima.
- **`@hivemagnus/emberfold-server` depends on `@hivemagnus/hive-common` 0.12.1** (was 0.10.0),
  an exact pin as before, with the same Node floor and the same dependencies of its own. The
  core package `@hivemagnus/emberfold` has no such dependency and is unaffected. Two things
  can be noticed in the service: the default request log masks more (a `name=value` or
  `name: value` pair whose name ends in a secret word, such as `NODE_TOKEN=...`, shows
  `[REDACTED]`), and an Oathweave token whose `act` claim is malformed is refused with `401`.

### Security

- A request to the service could ask the summarizer for an output or prompt budget of any
  size, which the provider was then asked to generate or read. The three options are bounded.
- The service could be exposed on every interface by the configuration file alone. A
  non-loopback bind now needs an explicit flag or environment setting.
- With the optional `oathweave` block, the service read the answer of `jwks_url` whatever its
  size, so the identity endpoint, or whatever answered in its place, could exhaust its memory.
  The key set is now read with a 256 KiB limit and checked to be a key set first
  (`@hivemagnus/hive-common` 0.12.1). A larger or malformed answer gets the same retryable
  `503 AUTH_UNAVAILABLE` as failed key discovery; no token is accepted. The static bearer is
  unaffected.

## 0.7.1

- Security: OpenSSL 4.0.4 in the image (CVE-2026-107494, CVE-2026-124709). No behaviour change.

## 0.7.0

### Added

- `fitWithManifest(...)` in `@hivemagnus/emberfold/compat` takes the same arguments as `fitModelMessages` and returns the same fit plus `manifest`, an `emberfold-attention-manifest/1` record written while the fitter decides, not reconstructed afterwards. Per source message it gives the disposition (`retained`, `checkpointed`, `shortened`, `omitted`), reason codes (for example `protected-instruction`, `objective`, `pinned-non-transaction`, `recency-window`, `budget-pressure`, `oldest-first`, `checkpoint-summarized`, `tool-result-truncated`), the removal rank, the character budget at decision time, and replay references: index, message SHA-256, tool call IDs, the removed transaction's digest as listed in the checkpoint, and the kept excerpt's offsets and digest for a shortened tool result. It also lists every dropped or shortened candidate, flags those carrying tool results or user text as possibly neglected, records each budget attempt, and states its limitation: context selection, not model-internal attention. `AttentionManifestSchema` (root and `compat` entries) and `contracts/AttentionManifest.schema.json` describe it.

### Upgrade notes

- No change to fitting: `fitModelMessages`, `compactModelMessages` and `describeModelContext` return exactly what they did in 0.6.0. To record reasons, a consumer such as Ardent switches its fit call to `fitWithManifest` and passes `manifest` in its model-boundary event. The HTTP service, CLI and Hermes plugin use the summarizing `prepare` engine, not this fitter, and are unchanged.

## 0.6.0

- The compatibility fitter exposes an optional message-level disposition report for a completed fit, including checkpoint rewrites, shortened results, and omitted messages.

### Changed

- CI's Ardent compatibility gate checks the reviewed consumer Ardent 3.6.0 (commit
  `5ff1b5393b4b4dcf512b29c754d6ecc3c152d4d2`, which declares Emberfold `0.4.0`) instead of
  Ardent 3.3.0; `docs/MAGNUS.md` says so and links Magnus's current context-only adoption
  protocol instead of the 1.1.12 tag.
- `npm run verify` (and so CI) fails when a document names a version that is no longer current
  (`npm run check:doc-versions`): Emberfold image and package versions (or the core release the
  Hermes plugin pins), the reviewed Ardent release (must match the compatibility gate's commit),
  the Hermes plugin version, links into a Hive suite release, and "Hive X.Y.Z pins …" claims,
  which name no version because the signed suite release manifest is their only source.

## Hermes Plugin 0.2.1 - 2026-12-07

- `tokenizer_url` is sent the conversation to count its tokens, so it is now used only over
  HTTPS, on a loopback address, or when it is the model server the requests already go to
  (same scheme, host and port as the model route). A plain-HTTP tokenizer on another host is
  no longer called: counts fall back to labeled estimates with the limitation "Tokenizer URL
  is plain HTTP to another host", or, with `require_measured_tokens: true`, the request is
  refused with `TOKENIZER_URL_INSECURE`. Setups whose tokenizer is their own llama.cpp model
  server, which is what `hermes emberfold setup` configures, keep measuring as before.

- The plugin now pins `@hivemagnus/emberfold@0.5.1` instead of 0.4.0, so its context preparation gets the 0.5.0 summarizer and fitting changes: summarizer excerpts carry each message's `role` and, on its first excerpt, its `tool_call_id` and a bounded rendering of its `tool_calls`, so the compression model can tell user, assistant and tool text apart and sees the calls an assistant made; `fitContext` no longer splits a surrogate pair when it shortens a tool result; identical input is measured once per operation and clearly oversized candidate prompts are rejected without a `count` round trip. 0.5.1 changes only the HTTP service, which the plugin does not use. The bridge protocol, `plugin.yaml` hooks and Node floor are unchanged.

### Upgrade notes

- After installing 0.2.1 (`hermes plugins install ... --ref COMMIT --force --enable`), reinstall the plugin's pinned lockfile with `hermes emberfold setup --install-deps`; otherwise the plugin refuses to start with `DEPENDENCY_VERSION_MISMATCH`.
- Summarization prompts are somewhat longer, because excerpts now include roles and tool calls; the summary budget and the output schema are unchanged.
- No Hermes state or database migration. To roll back, reinstall 0.2.0 at its release commit with `--force` and restore its Node dependencies; never restore an old database.

## [0.5.1] - 2026-11-28

### Changed

- The service uses `@hivemagnus/hive-common` 0.10.0 (was 0.7.0) and its `/secrets` `matchesSha256Digest()` for the static bearer check instead of its own constant-time comparison. The check is unchanged: the whole `Authorization` header must be exactly `Bearer <token>`, compared digest against digest. HiveCommon 0.8.0 to 0.10.0 only add exports, so nothing to do when upgrading.
- Dependabot now opens one grouped weekly pull request (group `hivemagnus`) for `@hivemagnus/*` package updates, so suite package bumps arrive together. Repository configuration only; nothing to do when upgrading.

### Upgrade notes

- No behaviour change and no database, schema or state migrations: a Hive suite upgrade needs no `--allow-migrations` for Emberfold. Downgrade to 0.5.0 is safe.
- The Hermes plugin is released separately; this release does not change any installed `hermes-v*` plugin.

## Hermes Plugin 0.2.0 - 2026-11-26

- The plugin now pins `@hivemagnus/emberfold@0.4.0` instead of 0.1.0, so its context preparation gets the 0.4.0 fixes (later tool results of 512 characters or more are no longer over-truncated, provider failures carry stable codes). The plugin reads the expected engine version from its own `package.json` rather than a hard-coded copy.
- The plugin requires Node `^24.22.3` or `^26.13.1` (previously `^24.22.1` or `^26.13.0`), matching the core packages' patched-runtime floor.

### Upgrade notes

- After installing 0.2.0 (`hermes plugins install ... --ref COMMIT --force --enable`), reinstall the plugin's pinned lockfile with `hermes emberfold setup --install-deps`; otherwise the plugin refuses to start with `DEPENDENCY_VERSION_MISMATCH`.
- Hosts on an older Node patch get `NODE_UNSUPPORTED: require ^24.22.3 or ^26.13.1`; upgrade Node first.
- No Hermes state or database migration: Hermes still owns transcripts and compression commits, and the plugin's private indexes are recoverable derived state. To roll back, reinstall 0.1.1 at its release commit with `--force` and restore its Node dependencies; never restore an old database.
- This release pins core 0.4.0, not 0.5.0; no core package or image is republished.

## [0.5.0] - 2026-11-26

### Upgrade notes

- No database, schema or state migrations: the library, CLI and service are stateless, so a Hive suite upgrade needs no `--allow-migrations` for Emberfold.
- An `http` provider with `api_key_env` must use an `https:` URL unless the host is loopback, or the service and CLI fail at startup with `Invalid provider URL: a provider credential requires HTTPS unless the host is loopback`. Move the provider behind TLS or reach it through a loopback tunnel or proxy.
- The Codex child process receives only the allowlisted environment. Move any other variable your Codex setup needs into Codex's own configuration or a `CODEX_*` name.
- Service request logs are HiveCommon JSON records (`time`, `level`, `msg`, `service`, `request_id`, `trace_id`, `error`) and record the matched route instead of the raw URL. Update log parsers that read the old fields only. `/healthz` and `/readyz` are unchanged; `/health/live`, `/health/ready` and authenticated `GET /metrics` are new.
- Oathweave service tokens are opt-in through the new `oathweave` configuration block; without it authentication is unchanged.
- Downgrade to 0.4.0 is safe after removing any `oathweave` block (0.4.0 rejects unknown configuration keys); 0.4.0 again accepts credentialed plain-HTTP providers and passes Codex the full environment. Callers of `POST /v1/recall` or `/metrics` lose those endpoints.
- The Hermes plugin is released separately; this release does not change any installed `hermes-v*` plugin.

### Security

- An `http` provider that sends a credential (`api_key_env`) now requires an `https:` URL unless the host is loopback (`localhost`, `127.0.0.0/8`, `[::1]`). Previously the Bearer token was sent over plain HTTP to any host. **Upgrade note:** a configuration such as `"base_url": "http://model.example.com:8000/v1"` with `api_key_env` now fails at startup with `Invalid provider URL: a provider credential requires HTTPS unless the host is loopback`; move the provider behind TLS, or reach it through a loopback tunnel or proxy. Providers without a credential are unchanged.
- The Codex child process no longer inherits the whole environment. It receives an allowlist (`HOME`, `PATH`, user, locale, time zone, temporary and XDG directories, CA and proxy settings, `CODEX_*`, and `OPENAI_API_KEY`/`OPENAI_BASE_URL` only with `auth_mode: "apiKey"`), so the service token and other providers' credentials no longer reach the model-driven process. The new `codexEnvironment()` export shows the filtering. **Upgrade note:** if your Codex setup depends on another variable, set it in Codex's own configuration or with a `CODEX_*` name.

### Added

- The HTTP service can accept Oathweave client-credentials tokens alongside the static bearer (new optional `oathweave` configuration: issuer, optional native issuers, JWKS URL, audience `emberfold` and scope `emberfold:context` by default). Tokens must be service tokens for that exact audience and carry the scope in `scope` or `permissions`; request logs record which caller was authenticated. Without `oathweave`, authentication is unchanged.
- `POST /v1/recall` on the HTTP service returns original messages by ID, like the CLI's `recall`.
- Authenticated Prometheus `GET /metrics`: requests by operation and status, request duration, compactions, provider failures by code, requests in flight and readiness.
- The service uses `@hivemagnus/hive-common` 0.7.0: suite health paths `/health/live` and `/health/ready`, `X-Request-Id` on every response (the caller's when valid), and structured JSON request logs with request and trace IDs, the error code and `x-hive-execution` attribution.

### Fixed

- `fitContext` no longer splits a surrogate pair when it shortens a tool result.
- With a provider tokenizer, identical input is measured once per operation, and candidate prompts that the local estimate (scaled by the last measured ratio) puts more than 25% over budget are rejected without a provider call. A fit is still always decided by a measurement. This removes most tokenizer round trips while halving summarizer chunks and shortening tool results.
- `npm test` builds the workspace first, so a stale `dist/` no longer makes local test runs fail.
- The Ardent compatibility gate in CI now checks Ardent 3.3.0, the shipping consumer, instead of the 2.1.1 extraction commit, and keeps every `@types/*` package Ardent declares so its full typecheck runs.
- The service matches routes by path, so `/healthz?probe=1` answers instead of returning 401, and a query string on an API path no longer gives 404. Request logs record the matched route instead of the raw URL, so query strings are never logged.

### Changed

- Documentation checked against the source: AGENTS, README and operations guidance, and the current Ardent release's exact `@hivemagnus/emberfold` pin.
- Request log lines now come from HiveCommon's logger (`time`, `level`, `msg`, `service` fields added, secrets redacted) and carry `request_id`, `trace_id` and, on failure, `error`. A custom `log` sink passed to `createEmberfoldServer` receives the same record fields as before plus these. The `/healthz` and `/readyz` bodies are unchanged.
- Summarizer excerpts now carry the message `role`, and on a message's first excerpt its `tool_call_id` and a bounded rendering of its `tool_calls` (at most 16 calls, each with its ID, function name and arguments cut to 512 characters; `tool_calls_omitted` counts the rest). Previously the summarizer saw only message text, so it could not tell user, assistant and tool text apart, and the calls an assistant made were dropped. When a message's calls cannot fit the summarizer input budget, only the call IDs and names are kept. The evaluation adds a tool-call scenario whose answer exists only in a tool call. Custom summarizers that parse the prompt see the new optional fields; existing fields are unchanged.

## [0.4.0] - 2026-11-13

### Fixed

- HTTP provider and tokenizer failures now carry stable codes. An unreachable provider, a provider timeout, or a non-JSON or malformed provider response is reported as `PROVIDER_FAILED` (`TOKENIZER_UNAVAILABLE` for token counting) instead of an uncoded error. The service previously answered these with `400` or `422` `INVALID_REQUEST`, and the CLI exited 2 as if the input were invalid; the service now answers `422` with the provider code and the CLI exits 4. Caller cancellation is passed through unchanged.
- Model output that is still unparseable or schema-invalid after the repair attempt fails with `INVALID_SUMMARY` instead of surfacing as a malformed request (`400`) from the service.
- Malformed Codex app-server replies fail with `CODEX_PROTOCOL_INVALID` instead of an uncoded validation error.
- The CLI reports an expired `timeout_ms` deadline as `DEADLINE_EXCEEDED` with exit code 4 instead of `INVALID_INPUT` with exit code 2.
- The service answers an oversized request body with `413` without abandoning the connection mid-upload. It discards the rest of the body for at most five seconds (or `timeout_ms`, if shorter), so a client that is still sending reads the response, and the connection stays usable.
- `fitContext` stops shortening tool results once the prompt fits. Previously, after the first shortened result brought the prompt within budget, every remaining unprotected tool result of 512 characters or more was still cut to at most half its length.

### Changed

- `tokenEstimate` has one implementation, exported unchanged from `@hivemagnus/emberfold` and `@hivemagnus/emberfold/compat`.

## [0.3.0] - 2026-11-12

- Add an opt-in `emberpath` provider type for the service and CLI. It shares the `http` implementation, takes the gateway root from `base_url` or `EMBERPATH_URL` (appending `/v1`), and sends the client key from `EMBERPATH_API_KEY` as a Bearer token. Existing provider configurations are unchanged.

## [0.2.3] - 2026-11-11

- Require patched Node.js 24.22.3 or 26.13.1, and refresh build and runtime image pins for upstream TLS and HTTP/2 security fixes.

## [0.2.2] - 2026-11-10

### Security

- Run containers on the pinned, patched Node 26 runtime with maintained system libraries.

## 0.2.1 - 2026-11-05

### Security

- Pin both image stages to `node:24.22.1-bookworm-slim@sha256:be8204d4bd327363357f532187b752ff62759c31bedf98e9e18fc08c9cbd605c` (same Node, refreshed Debian).
- Remove npm, npx, Corepack, Yarn, apt, and libapt-pkg6.0 from the runtime image after production dependencies are installed. The service runs only Node. This removes the fixable findings in npm's bundled brace-expansion 5.0.9 and undici 6.28.0 and in apt/libapt-pkg6.0 2.6.1 (CVE-2026-109518). The dpkg database is kept so scanners still inventory OS packages.
- Trivy 0.70.0 reports no fixable HIGH or CRITICAL findings in the runtime image. Debian publishes no fix yet for: CVE-2023-45853 (zlib1g, CRITICAL, will not fix), CVE-2026-76844 (zlib1g), CVE-2025-69720 (ncurses), CVE-2026-16742 (libsystemd0, libudev1), CVE-2026-41992 (gzip), CVE-2026-53613, CVE-2026-53615, and CVE-2026-78410 (util-linux), CVE-2026-54369 (libacl1), and CVE-2026-9538 (perl-base).

## 0.2.0 - 2026-11-05

- Publish the service image for linux/amd64 and linux/arm64 as one multi-architecture index with a build provenance attestation, refusing to overwrite an existing version tag.
- Install Hermes sidecar dependencies in the release workflow so release verification matches CI.
- Reconcile recorded Ardent and Hermes adoption milestones, pin Hermes onboarding to plugin 0.1.1, and document independent releases, dependency repair, shared-gateway safety, and recovery boundaries.
- Review Magnus 1.1.8 and add isolated packed-engine compatibility checks against Ardent's context tests and runtime types on both supported Node lines.
- Refresh rollout guidance to distinguish historical authority failures from current managed-ownership restrictions.
- Pin transitive development dependency minimatch to 11.0.1 to fix GHSA-g3hv-75wg-m249 (glob preprocessing denial of service) until upstream tooling adopts the patched major version.
- Add regression coverage for bounded glob preprocessing through each affected tooling dependency.

## Hermes Plugin 0.1.1 - 2026-11-03

- Capture complete provider tool schemas through read-only request middleware instead of budget-counting sanitized observer projections.
- Label tokenizer-unavailable estimates explicitly; keep measured-only policies fail-closed.
- Recover stripped native-gateway checkpoint markers from matching committed message identities, preserving checkpoint ancestry on manual compression and rebuild.
- Preserve unpersisted current exchanges during automatic preflight without publishing temporary identities as historical sources.
- Include the complete summary schema in counted summarizer input, including bounded citations per item.

## Hermes Plugin 0.1.0 - 2026-11-03

- Add the standard Hermes context-engine plugin with local pinned sidecar, guided onboarding, host-owned summarization, source recovery, and scoped rollback.
- Preserve Hermes's authoritative transcript and commit fences, including original-row recovery independent of display projections.

## 0.1.0

- Extract deterministic prompt fitting and checkpoint preparation from Ardent.
- Add storage-independent context preparation, exact protected spans, source recovery, and checkpoint rebuilding.
- Add general, creative, and reflective profiles with attributed, unverified summary items and explicit relationships.
- Add optional Codex and compatible HTTP adapters, JSON CLI, authenticated stateless service, and deployment tooling.
