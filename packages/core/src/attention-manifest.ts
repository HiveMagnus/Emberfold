import { z } from 'zod';
import type { ChatMessage } from './contracts.js';
import { sha256 } from './integrity.js';

export const ATTENTION_MANIFEST_VERSION = 'emberfold-attention-manifest/1';
export const ATTENTION_MANIFEST_LIMITATION =
  'Context selection, not model-internal attention: this manifest records which source messages the fitter placed in the model request and why. It does not measure what the model attended to or what influenced its output.';

/**
 * Why the fitter kept, rewrote, shortened or dropped a source message. Each code names a rule
 * the compatibility fitter actually applies; the fitter has no tags, pins or deduplication input.
 */
export const AttentionReasonSchema = z.enum([
  'within-budget',            // the whole request fit; nothing was compacted
  'no-tool-transaction',      // over the character limit, but nothing removable exists (returned unchanged)
  'protected-instruction',    // the system policy is always kept verbatim at the head of the checkpoint
  'checkpoint-rewritten',     // the system message was rewritten to carry the context checkpoint
  'prior-checkpoint-carried', // an earlier checkpoint's transaction summaries were carried forward
  'objective',                // the last user message before the first tool call; also copied into the checkpoint
  'pinned-prefix',            // messages before the first tool transaction are never removed
  'pinned-non-transaction',   // user and assistant text after the first tool call (e.g. corrections) is never removed
  'recency-window',           // the latest tool transaction is never removed
  'budget-pressure',          // the decision was made because the request exceeded the character limit
  'oldest-first',             // complete tool transactions are removed oldest first (see priorityRank)
  'whole-transaction',        // a tool call and all of its results are removed together
  'checkpoint-summarized',    // the removed transaction's call names, IDs and digest are listed in the checkpoint
  'checkpoint-summary-evicted', // removed, and its summary fell outside the checkpoint's last 30 entries
  'budget-satisfied',         // removable, but the limit was met before its rank was reached
  'tool-result-truncated',    // a long tool result was replaced by a bounded excerpt plus its journal digest
  'below-truncation-threshold' // a tool result short enough to survive the truncation pass unchanged
]);
export type AttentionReason = z.infer<typeof AttentionReasonSchema>;

const Sha = z.string().regex(/^[a-f0-9]{64}$/);
const BudgetPoint = z.object({ limitChars: z.number().int().positive(), sizeChars: z.number().int().nonnegative() }).strict();
export const AttentionSourceSchema = z.object({
  index: z.number().int().nonnegative(),
  role: z.enum(['system', 'user', 'assistant', 'tool']),
  sha256: Sha,
  toolCallId: z.string().optional(),
  toolCallIds: z.array(z.string()).optional(),
  transaction: z.number().int().nonnegative().nullable(),
  duplicateOf: z.number().int().nonnegative().nullable(),
  disposition: z.enum(['retained', 'checkpointed', 'shortened', 'omitted']),
  outputIndex: z.number().int().nonnegative().nullable(),
  outputSha256: Sha.nullable(),
  reasons: z.array(AttentionReasonSchema).min(1),
  priorityRank: z.number().int().positive().nullable(),
  budget: BudgetPoint.nullable(),
  transactionSha256: Sha.optional(),
  segments: z.array(z.object({ start: z.number().int().nonnegative(), end: z.number().int().nonnegative(),
    sha256: Sha }).strict()).optional(),
  contentSha256: Sha.optional(),
  possiblyNeglected: z.boolean()
}).strict();
export type AttentionSource = z.infer<typeof AttentionSourceSchema>;
export const AttentionManifestSchema = z.object({
  version: z.literal(ATTENTION_MANIFEST_VERSION),
  unit: z.literal('message'),
  fitter: z.literal('emberfold-compat-fitter'),
  budget: z.object({
    maxInputTokens: z.number().int().positive(), inputTokens: z.number().int().nonnegative(),
    tokenizer: z.enum(['provider', 'estimate']), initialLimitChars: z.number().int().positive(),
    limitChars: z.number().int().positive(), originalChars: z.number().int().nonnegative(), outputChars: z.number().int().nonnegative(),
    attempts: z.array(z.object({ limitChars: z.number().int().positive(), changed: z.boolean(),
      inputTokens: z.number().int().nonnegative(), fits: z.boolean() }).strict()).min(1),
    truncation: z.object({ sizeChars: z.number().int().nonnegative(), thresholdChars: z.number().int().positive(),
      excerptChars: z.number().int().positive() }).strict().nullable()
  }).strict(),
  goal: z.object({ objectiveIndex: z.number().int().nonnegative().nullable(), sourceIds: z.number().int().nonnegative(),
    artifactIds: z.number().int().nonnegative(), priority: z.literal('positional') }).strict(),
  checkpoint: z.object({ priorSummaries: z.number().int().nonnegative(), newSummaries: z.number().int().nonnegative(),
    carriedSummaries: z.number().int().nonnegative() }).strict().nullable(),
  sources: z.array(AttentionSourceSchema),
  dropped: z.array(z.object({ index: z.number().int().nonnegative(), role: AttentionSourceSchema.shape.role,
    disposition: z.enum(['shortened', 'omitted']), reasons: z.array(AttentionReasonSchema).min(1),
    possiblyNeglected: z.boolean() }).strict()),
  possiblyNeglected: z.array(z.number().int().nonnegative()),
  output: z.object({ count: z.number().int().nonnegative(), sha256: z.array(Sha) }).strict(),
  limitations: z.array(z.string()).min(1)
}).strict();
export type AttentionManifest = z.infer<typeof AttentionManifestSchema>;

/** What one deterministic compaction pass decided, recorded as it decided it. Internal. */
export type CompactionTrace = {
  limitChars: number; originalChars: number; firstTool: number;
  unchanged: 'within-budget' | 'no-tool-transaction' | null;
  priorCheckpoint: boolean; priorSummaries: number;
  groups: { sources: number[]; fixed: boolean }[];
  evictions: { group: number; sizeChars: number; transactionSha256: string }[];
  truncation: { sizeChars: number; thresholdChars: number; excerptChars: number } | null;
  truncations: { source: number; contentSha256: string; end: number }[];
  outputSources: number[];
};
export type FitAttempt = { limitChars: number; changed: boolean; inputTokens: number; fits: boolean };

const digest = (message: ChatMessage): string => sha256(JSON.stringify(message));

/** Turn the fitter's recorded decisions into a versioned, source-referenced manifest. Internal. */
export function buildAttentionManifest(input: {
  original: readonly ChatMessage[]; fitted: readonly ChatMessage[]; trace: CompactionTrace; attempts: FitAttempt[];
  initialLimitChars: number; maxInputTokens: number; inputTokens: number; tokenizer: 'provider' | 'estimate';
  sourceIds: number; artifactIds: number;
}): AttentionManifest {
  const { original, fitted, trace } = input;
  if (trace.outputSources.length !== fitted.length) throw new Error('ATTENTION_MANIFEST_MISMATCH: output length differs');
  const fittedDigests = fitted.map(digest);
  const outputOf = new Map<number, number>();
  trace.outputSources.forEach((source, outputIndex) => {
    if (outputOf.has(source)) throw new Error('ATTENTION_MANIFEST_MISMATCH: source emitted twice');
    outputOf.set(source, outputIndex);
  });
  const groupOf = new Map<number, number>();
  trace.groups.forEach((group, index) => { for (const source of group.sources) groupOf.set(source, index); });
  // Removal order: complete, non-fixed transactions oldest first; the latest one is never removable.
  const transactions = trace.groups.map((group, index) => ({ group, index })).filter(item => !item.group.fixed).map(item => item.index);
  const latest = transactions.at(-1);
  const rankOf = new Map(transactions.filter(index => index !== latest).map((index, rank) => [index, rank + 1]));
  const evicted = new Map(trace.evictions.map((item, order) => [item.group, { ...item, order }]));
  const truncated = new Map(trace.truncations.map(item => [item.source, item]));
  const totalSummaries = trace.priorSummaries + trace.evictions.length;
  const carried = Math.min(30, totalSummaries);
  const objectiveIndex = (() => {
    if (trace.firstTool < 1) return null;
    for (let index = trace.firstTool - 1; index >= 1; index--) if (original[index]?.role === 'user') return index;
    return null;
  })();
  const firstSeen = new Map<string, number>();
  const sources: AttentionSource[] = original.map((message, index) => {
    const hash = digest(message);
    const duplicateOf = firstSeen.get(hash) ?? null;
    if (duplicateOf === null) firstSeen.set(hash, index);
    const outputIndex = outputOf.get(index) ?? null;
    const outputSha256 = outputIndex === null ? null : fittedDigests[outputIndex]!;
    const group = groupOf.get(index);
    const removal = group === undefined ? undefined : evicted.get(group);
    const cut = truncated.get(index);
    const reasons: AttentionReason[] = [];
    let budget: AttentionSource['budget'] = null;
    let priorityRank: number | null = group === undefined ? null : rankOf.get(group) ?? null;
    let disposition: AttentionSource['disposition'];
    if (trace.unchanged) {
      disposition = 'retained';
      reasons.push(trace.unchanged);
      priorityRank = null;
    } else if (index === 0) {
      disposition = 'checkpointed';
      reasons.push('protected-instruction', 'checkpoint-rewritten', 'budget-pressure');
      if (trace.priorCheckpoint) reasons.push('prior-checkpoint-carried');
      budget = { limitChars: trace.limitChars, sizeChars: trace.originalChars };
    } else if (index < trace.firstTool) {
      disposition = 'retained';
      if (index === objectiveIndex) reasons.push('objective');
      reasons.push('pinned-prefix');
    } else if (removal) {
      disposition = 'omitted';
      reasons.push('budget-pressure', 'oldest-first', 'whole-transaction',
        trace.priorSummaries + removal.order >= totalSummaries - 30 ? 'checkpoint-summarized' : 'checkpoint-summary-evicted');
      budget = { limitChars: trace.limitChars, sizeChars: removal.sizeChars };
    } else if (group !== undefined && trace.groups[group]!.fixed) {
      disposition = 'retained';
      reasons.push('pinned-non-transaction');
    } else {
      if (group === latest) reasons.push('recency-window');
      else reasons.push('budget-satisfied');
      if (cut) {
        disposition = 'shortened';
        reasons.push('tool-result-truncated', 'budget-pressure');
        budget = { limitChars: trace.limitChars, sizeChars: trace.truncation!.sizeChars };
      } else {
        disposition = 'retained';
        if (trace.truncation && message.role === 'tool') reasons.push('below-truncation-threshold');
      }
    }
    const expected = disposition === 'omitted' ? null : disposition === 'retained' ? hash : undefined;
    if (expected === null ? outputIndex !== null : outputIndex === null || (expected !== undefined && expected !== outputSha256))
      throw new Error('ATTENTION_MANIFEST_MISMATCH: recorded decision differs from fitted output');
    const content = message.content ?? '';
    return {
      index, role: message.role, sha256: hash,
      ...(message.tool_call_id ? { toolCallId: message.tool_call_id } : {}),
      ...(message.tool_calls?.length ? { toolCallIds: message.tool_calls.map(call => call.id) } : {}),
      transaction: group !== undefined && !trace.groups[group]!.fixed ? group : null,
      duplicateOf, disposition, outputIndex, outputSha256, reasons, priorityRank, budget,
      ...(removal ? { transactionSha256: removal.transactionSha256 } : {}),
      ...(cut ? { contentSha256: cut.contentSha256, segments: [{ start: 0, end: cut.end, sha256: sha256(content.slice(0, cut.end)) }] } : {}),
      possiblyNeglected: (disposition === 'omitted' || disposition === 'shortened') && (message.role === 'tool' || message.role === 'user')
    };
  });
  const dropped = sources.filter((row): row is AttentionSource & { disposition: 'shortened' | 'omitted' } =>
    row.disposition === 'omitted' || row.disposition === 'shortened')
    .map(row => ({ index: row.index, role: row.role, disposition: row.disposition, reasons: row.reasons, possiblyNeglected: row.possiblyNeglected }));
  return {
    version: ATTENTION_MANIFEST_VERSION, unit: 'message', fitter: 'emberfold-compat-fitter',
    budget: { maxInputTokens: input.maxInputTokens, inputTokens: input.inputTokens, tokenizer: input.tokenizer,
      initialLimitChars: input.initialLimitChars, limitChars: trace.limitChars, originalChars: trace.originalChars,
      outputChars: JSON.stringify(fitted).length, attempts: input.attempts, truncation: trace.truncation },
    goal: { objectiveIndex: trace.unchanged ? null : objectiveIndex, sourceIds: input.sourceIds, artifactIds: input.artifactIds, priority: 'positional' },
    checkpoint: trace.unchanged ? null : { priorSummaries: trace.priorSummaries, newSummaries: trace.evictions.length, carriedSummaries: carried },
    sources, dropped, possiblyNeglected: sources.filter(row => row.possiblyNeglected).map(row => row.index),
    output: { count: fitted.length, sha256: fittedDigests },
    limitations: [ATTENTION_MANIFEST_LIMITATION]
  };
}
