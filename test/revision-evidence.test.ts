import { expect, test } from 'vitest';
import { selectRevisionEvidence, sha256, type RevisionEvidenceRequest } from '../packages/core/src/index.js';
const history = [
  { id: 'prior', role: 'user', content: 'Old note' },
  { id: 'offer', role: 'assistant', content: 'Move to the kitchen?' },
  { id: 'accept', role: 'user', content: 'Yes.' }
];
const request: RevisionEvidenceRequest = { namespace: 'request', field: 'room', head: 'accept', max_tokens: 1024,
  revisions: history.map(m => ({ namespace: 'request', field: 'room', revision: m.id,
    source: { message_id: m.id, role: m.id === 'offer' ? 'assistant' : 'user', source_sha256: sha256(m.content),
      start: m.id === 'offer' ? 12 : 0, end: m.id === 'offer' ? 19 : m.content.length },
    dependencies: m.id === 'accept' ? ['offer'] : [] })) };
test('select only cited spans in source order without mutating context', () => {
  const result = selectRevisionEvidence(request, history);
  expect(result.spans.map(s => s.text)).toEqual(['kitchen','Yes.']);
  expect(result.historical_status).toBe('historical_unverified');
  expect(() => selectRevisionEvidence({ ...request, max_tokens: result.estimated_tokens - 1 }, history)).toThrow(/BUDGET/);
});
test('reject stale, absent, cross-field, cross-namespace and cyclic evidence', () => {
  for (const data of [history.slice(2), [...history].reverse(), history.map(m => ({ ...m, content: 'edited' })), [...history,history[0]]])
    expect(() => selectRevisionEvidence(request, data)).toThrow();
  for (const patch of [{field:'genre'}, {namespace:'other'}, {dependencies:['accept']}]) {
    const revisions = request.revisions.map(r => r.revision === 'offer' ? {...r,...patch} : r);
    expect(() => selectRevisionEvidence({...request,revisions},history)).toThrow();
  }
});

import { selectRevisionReview } from '../packages/core/src/index.js';
test('review retrieves just one earlier branch, checking combined budget, dependency order and revoked references', () => {
  const r = { ...request, previous: 'prior' };
  const evidence = selectRevisionReview(r, history);
  expect(evidence.spans.map(s => s.revision)).toEqual(['prior', 'offer', 'accept']);
  expect(selectRevisionReview({ ...r, previous: 'offer' }, history).spans).toHaveLength(2);
  expect(() => selectRevisionReview({ ...r, max_tokens: evidence.estimated_tokens - 1 }, history)).toThrow(/BUDGET/);
  expect(() => selectRevisionReview({ ...r, head: 'prior', previous: 'accept' }, history)).toThrow(/ORDER/);
  expect(() => selectRevisionReview(r, history.slice(1))).toThrow(/UNAVAILABLE/);
  expect(() => selectRevisionReview({ ...r, revisions: r.revisions.map(x => x.revision === 'prior' ? { ...x, field: 'genre' } : x) }, history)).toThrow(/SCOPE/);
});
