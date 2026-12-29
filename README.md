# Emberfold

Emberfold helps developers carry conversation context between local and hosted agents.

```console
$ npx --yes @hivemagnus/emberfold-cli --help
emberfold prepare|inspect|rebuild|recall --input FILE|- [--output FILE] [--config FILE] [--dry-run]
emberfold serve --config FILE [--allow-non-loopback]
```

**Try it on its own.** Use `npx --yes @hivemagnus/emberfold-cli --help` to explore the CLI without starting a service.

**In Hive 4.** The full Agent server profile includes Emberfold. Ops manages the installation link.

[Hive:Magnus](https://hivemagnus.com/) · [Emberfold guide](https://hivemagnus.com/guides/emberfold.md)

## What carries forward

Emberfold prepares what an agent carries into its next model request: recent
conversation, decisions, corrections, unresolved work, exact protected passages,
and references back to original sources.

## Interfaces

- `@hivemagnus/emberfold`: storage-independent TypeScript library.
- `@hivemagnus/emberfold-cli`: `emberfold prepare`, `inspect`, `rebuild`, `recall`, and `serve`.
- `@hivemagnus/emberfold-server`: optional authenticated stateless HTTP wrapper.
- `emberfold-hermes`: standard Hermes context-engine plugin with a local Node worker.

Ardent imports the library directly. The service is optional and holds no
authoritative transcript or checkpoint head. Hosts publish candidates with
transactional source, policy, and head checks.

Emberfold is one product in the [Hive:Magnus](https://github.com/HiveMagnus/Hive) suite. The
suite's `full` profile runs the service image; the library and CLI work on their own.

## Install

The three packages are published on npm at the same version (currently `0.11.3`):

```bash
npm install @hivemagnus/emberfold            # library
npm install -g @hivemagnus/emberfold-cli     # the emberfold command
```

The service image is `ghcr.io/hivemagnus/emberfold` (linux/amd64 and linux/arm64, exact
version tags). It listens on port 8096, reads `/config/service.json` and answers `/healthz`.
With the suite, `hive.sh` installs and configures it; on its own, see
[operations](docs/OPERATIONS.md#optional-http-service) for the configuration file.

```typescript
import { prepareContext } from '@hivemagnus/emberfold';

const result = await prepareContext({
  schema_version: 1,
  namespace: 'example:conversation',
  instructions: 'Current application instructions',
  history: [], exchanges: [],
  current: [{ id: 'message-1', role: 'user', content: 'Continue the task.' }],
  budget: { context_tokens: 16000, output_reserve_tokens: 4000 }
});
```

Provide a summarizer adapter when older exchanges need compression. Configure
providers explicitly; no network call or cloud fallback happens implicitly.
Optional adapters are exported from `@hivemagnus/emberfold/adapters`.
The service and CLI accept `http`, opt-in `emberpath` (an Emberpath gateway; see
[operations](docs/OPERATIONS.md#routing-through-emberpath)), and `codex` providers.

## Hermes Agent

The [standard Hermes plugin](integrations/emberfold-hermes/README.md) runs
Emberfold locally and reuses Hermes's compression model and credentials. Use the full
commit in the installation command published with
[Hermes Plugin 0.2.11](https://github.com/HiveMagnus/Emberfold/releases/tag/hermes-v0.2.11)
in place of `RELEASE_COMMIT`:

```bash
hermes plugins install HiveMagnus/Emberfold/integrations/emberfold-hermes --ref RELEASE_COMMIT --enable
hermes emberfold setup
hermes emberfold status --json
```

Accept Hermes's separate Node dependency prompt. If skipped, use
`hermes emberfold setup --install-deps`. Setup requires consent for a synthetic
model check and configuration changes; restart the existing gateway before
verifying a real session. Installation alone is not activation.

No Emberfold account, remote service, or Hermes fork is required. Existing memory
providers remain independent. The plugin is versioned separately from the core:
plugin `0.2.11` pins `@hivemagnus/emberfold@0.11.3`. Follow the plugin's
[onboarding and rollback guide](integrations/emberfold-hermes/README.md) and
[scoped adoption checklist](integrations/emberfold-hermes/DEPLOYMENT.md).

## Preservation

General, creative, and reflective policies preserve different historical
information. Exact spans use JavaScript UTF-16 `start`/`end` offsets, message IDs,
the SHA-256 of the complete source content, and exact text. They remain outside
generated summaries. The caller retains originals and controls protection.

Summaries remain **historical and unverified**. Source digests and valid citations
do not prove semantic accuracy. Permissions, approvals, and external effect state
come from the owning application. See [security](SECURITY.md).

### Attention manifest

Ardent's budget fitter (`@hivemagnus/emberfold/compat`) can also report why it chose
each message: `fitWithManifest` returns the usual fit plus an
`emberfold-attention-manifest/1` record of every source message's disposition, reason
codes, removal rank, budget at decision time and source references, and lists dropped
or shortened tool and user content as possibly neglected. It describes context
selection only, not what the model attended to. See
[the schema](contracts/AttentionManifest.schema.json).

## CLI and HTTP

```bash
emberfold prepare --input conversation.json --config providers.json
emberfold prepare --input conversation.json --dry-run
emberfold inspect --input checkpoint-with-sources.json
emberfold rebuild --input conversation.json --config providers.json
emberfold recall --input source-request.json
emberfold serve --config service.json
```

`serve` listens on the configured `host`, `127.0.0.1` by default. A non-loopback host such as
`0.0.0.0` is refused unless `--allow-non-loopback` is given or
`EMBERFOLD_ALLOW_NON_LOOPBACK=true` is set; the container image sets it, because there the
published port decides who can reach the service.

JSON goes to stdout; diagnostics go to stderr. `--output` creates a new owner-only
file and never overwrites existing content. Dry runs make no model calls and do
not write output files. Exit codes: 0 success, 2 invalid input, 3 budget exhaustion,
4 provider/tokenizer unavailable or deadline exceeded.

HTTP exposes `POST /v1/prepare`, `/v1/checkpoints/validate`,
`/v1/checkpoints/rebuild` and `/v1/recall`, authenticated Prometheus `GET /metrics`,
plus metadata-only `/health/live`, `/health/ready`, `/healthz` and `/readyz`.
See [contracts](contracts/openapi.json), [operations](docs/OPERATIONS.md), and
[evaluation](docs/EVALUATION.md).

## Development

Use Node matching `package.json`, plus Python 3 for the Hermes plugin tests:

```bash
npm ci --ignore-scripts
npm ci --ignore-scripts --prefix integrations/emberfold-hermes
npm run verify
```

`npm run verify` is the full gate CI runs: build, typecheck, lint, tests, Hermes plugin
tests, contracts, privacy, packaged installs and the synthetic evaluation. See
[CONTRIBUTING.md](CONTRIBUTING.md).

Contract generation is `npm run contracts:write`.
All checked-in examples and test data are synthetic.

To verify a trusted [Ardent](https://github.com/HiveMagnus/Ardent) revision against
the candidate Emberfold package, run
`npm run compat:ardent -- --source ../Ardent --revision origin/main`. This uses
tracked source from that exact commit, not working-tree edits. It installs a
packed Emberfold candidate in a disposable Ardent project, typechecks the runtime,
and runs Ardent's context and checkpoint tests, including previous-reader rollback
and transactional publication fences. Neither checkout's tracked source nor
production data is modified. CI pins the reviewed Ardent revision; see
[compatibility](docs/MAGNUS.md).

Extracted from [Magnus / Ardent](https://github.com/HiveMagnus/Magnus).
See [NOTICE](NOTICE) and [Apache-2.0 license](LICENSE).

## Evidence for a field revision

The optional library function `selectRevisionEvidence(request, history)` retrieves exact
passages for a caller-selected revision. The host resolves identity, permissions, field
ownership, expiry and the current head first. Pass only authorized original messages from
that conversation. The selector follows explicit dependencies, such as a proposal cited by
a later acceptance. It returns the source spans in transcript order, with each role,
message ID, revision, full-source SHA-256 and UTF-16 offsets. The result is historical
and unverified. A source hash alone grants no access or permission.

```ts
import { selectRevisionEvidence, sha256 } from '@hivemagnus/emberfold';
const message = { id: 'm1', role: 'user', content: 'Use the den.' };
const evidence = selectRevisionEvidence({
  namespace: 'example:task', field: 'room', head: 'r1', max_tokens: 512,
  revisions: [{
    namespace: 'example:task', field: 'room', revision: 'r1',
    source: { message_id: 'm1', role: 'user', source_sha256: sha256(message.content), start: 8, end: 11 }
  }]
}, [message]);
```

Missing sources, changed text or roles, cross-field links, cycles, forward references and
insufficient budget fail the entire selection. The estimate covers the returned spans.
This library call does not alter checkpoints, call a provider or change default context fitting.

## Community

Ask usage questions and share examples in [Hive Discussions](https://github.com/HiveMagnus/Hive/discussions).
For a reproducible bug, [open an issue in Emberfold](https://github.com/HiveMagnus/Emberfold/issues/new/choose).

For suspected drift, `selectRevisionReview({ ...request, previous }, history)`
selects a particular earlier revision alongside the current head. The caller
authorizes the pair. Both paths must belong to the same field and namespace,
and their combined evidence must fit the supplied budget. A missing earlier
source fails the review. No unrelated history is included.
