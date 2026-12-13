# @hivemagnus/emberfold

Portable context continuity. See https://github.com/HiveMagnus/Emberfold for
the API contracts, examples, preservation semantics, operations, and evaluation.
Historical summaries are unverified data; callers retain authoritative originals.

### Revision evidence

`selectRevisionEvidence(request, history)` accepts a namespace, field, head revision ID,
revisions with exact source offsets and dependencies, and a `max_tokens` limit. Supply only
authorized messages in chronological order. The returned spans contain untrusted historical
text. The conservative token estimate covers the spans, excluding the caller's surrounding prompt.
See the repository README for the request contract.
