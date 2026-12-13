import { z } from 'zod';
import { MessageSchema } from './contracts.js';
import { sha256, tokenEstimate } from './integrity.js';

const key = z.string().min(1).max(256);
const ref = z.object({
  message_id: key, role: z.enum(['user', 'assistant']), source_sha256: z.string().regex(/^[a-f0-9]{64}$/),
  start: z.int().nonnegative(), end: z.int().positive()
}).strict();
const revision = z.object({
  namespace: key, field: key, revision: key, source: ref,
  dependencies: z.array(key).max(8).default([])
}).strict();
const selection = z.object({
  namespace: key, field: key, head: key, revisions: z.array(revision).min(1).max(256),
  max_tokens: z.int().positive()
}).strict();
export type RevisionEvidenceRequest = z.input<typeof selection>;

/** The host supplies already authorized history and an explicit head. No inferred authority or automatic history expansion. */
export function selectRevisionEvidence(request: RevisionEvidenceRequest, history: unknown) {
  const input = selection.parse(request);
  const messages = z.array(MessageSchema).parse(history);
  const indexed = new Map(messages.map((m, i) => [m.id, { m, i }]));
  const entries = new Map(input.revisions.map(r => [r.revision, r]));
  if (indexed.size !== messages.length || entries.size !== input.revisions.length) throw Error('DUPLICATE_EVIDENCE_ID');
  const selected = new Map<string, { index: number; ref: z.infer<typeof ref>; revision: string; text: string }>();
  function visit(id: string, before: number): void {
    const item = entries.get(id);
    if (!item || item.namespace !== input.namespace || item.field !== input.field) throw Error('EVIDENCE_SCOPE_MISMATCH');
    const source = item.source;
    const found = indexed.get(source.message_id);
    if (!found || found.m.role !== source.role || found.m.content === null || sha256(found.m.content) !== source.source_sha256)
      throw Error('EVIDENCE_UNAVAILABLE');
    if (found.i >= before) throw Error('EVIDENCE_ORDER_INVALID');
    if (selected.has(id)) return;
    const text = found.m.content.slice(source.start, source.end);
    if (source.end > found.m.content.length || !text.length || /[\uD800-\uDFFF]/u.test(text)) throw Error('EVIDENCE_SPAN_INVALID');
    selected.set(id, { index: found.i, revision: id, ref: source, text });
    for (const parent of item.dependencies) visit(parent, found.i);
  }
  visit(input.head, messages.length);
  const spans = [...selected.values()].sort((a, b) => a.index - b.index || a.ref.start - b.ref.start)
    .map(({ ref, revision, text }) => ({ ...ref, revision, text }));
  const tokens = tokenEstimate(spans);
  if (tokens > input.max_tokens) throw Error('EVIDENCE_BUDGET_EXCEEDED');
  return { spans, estimated_tokens: tokens, historical_status: 'historical_unverified' as const };
}

const review = selection.extend({ previous: key.nullable() });
export type RevisionReviewRequest = z.input<typeof review>;

/** Compare a host-authorized current revision and one explicitly selected predecessor.
 * Return a single chronological set. Fail the entire request if either branch is unavailable. */
export function selectRevisionReview(request: RevisionReviewRequest, history: unknown) {
  const { previous, ...input } = review.parse(request);
  const messages = z.array(MessageSchema).parse(history);
  const current = selectRevisionEvidence(input, messages);
  if (!previous) return { ...current, head: input.head, previous };
  const prior = selectRevisionEvidence({ ...input, head: previous }, messages);
  const position = new Map(messages.map((m, i) => [m.id, i]));
  const order = (span: typeof current.spans[number]): number => position.get(span.message_id)!;
  if (order(prior.spans.at(-1)!) >= order(current.spans.at(-1)!)) throw Error('EVIDENCE_ORDER_INVALID');
  const spans = [...new Map([...prior.spans, ...current.spans].map(s => [s.revision, s])).values()]
    .sort((a, b) => order(a) - order(b) || a.start - b.start);
  const tokens = tokenEstimate(spans);
  if (tokens > input.max_tokens) throw Error('EVIDENCE_BUDGET_EXCEEDED');
  return { ...current, spans, estimated_tokens: tokens, head: input.head, previous };
}
