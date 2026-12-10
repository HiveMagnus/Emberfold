import { afterEach, describe, expect, it } from 'vitest';
import type { Server } from 'node:http';
import { createSign, generateKeyPairSync, randomUUID } from 'node:crypto';
import { decodeAuditCursor, validateHiveAuditPage, type HiveAuditPage } from '@hivemagnus/hive-common/audit';
import { AUDIT_REFUSALS_PER_MINUTE, AuditTrail, createEmberfoldServer, type ServiceConfig } from '../packages/server/src/index.js';
import { fixture } from './fixtures.js';

const token = 'synthetic-test-bearer-token-for-fixtures-only';
const ISSUER = 'https://identity.example.com';
const { publicKey, privateKey } = generateKeyPairSync('rsa', { modulusLength: 2048 });
const jwks = { keys: [{ ...publicKey.export({ format: 'jwk' }), kid: 'synthetic-key', alg: 'RS256', use: 'sig' }] };
const fetchJwks = (async (input: string | URL | Request) =>
  String(input instanceof Request ? input.url : input) === `${ISSUER}/jwks` ? Response.json(jwks) : new Response('unavailable', { status: 503 })) as typeof fetch;
const encode = (value: unknown) => Buffer.from(JSON.stringify(value)).toString('base64url');
const sign = (claims: Record<string, unknown>) => {
  const now = Math.floor(Date.now() / 1000);
  const body = `${encode({ alg: 'RS256', kid: 'synthetic-key', typ: 'JWT' })}.${encode({ iss: ISSUER, aud: 'emberfold', sub: 'cindertrace-audit-emberfold',
    client_id: 'cindertrace-audit-emberfold', jti: randomUUID(), iat: now, exp: now + 300, actorType: 'SERVICE_ACCOUNT', token_type: 'access',
    permissions: ['emberfold:audit:read'], roles: [], ...claims })}`;
  return `${body}.${createSign('RSA-SHA256').update(body).sign(privateKey).toString('base64url')}`;
};
const oathweave = { issuer: ISSUER, jwks_url: `${ISSUER}/jwks` };

const servers: Server[] = [];
afterEach(async () => { for (const server of servers.splice(0)) { server.closeAllConnections(); await new Promise<void>(resolve => server.close(() => resolve())); } });
async function serve(config: Partial<ServiceConfig> = {}, audit?: AuditTrail) {
  const logs: Record<string, unknown>[] = [];
  const server = createEmberfoldServer(config, { EMBERFOLD_API_TOKEN: token }, record => logs.push(record), { fetch: fetchJwks, ...(audit ? { audit } : {}) });
  servers.push(server);
  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
  const address = server.address();
  if (!address || typeof address === 'string') throw new Error('Fixture listener unavailable');
  return { url: `http://127.0.0.1:${address.port}`, logs };
}
const exportPage = async (url: string, query = '', authorization = `Bearer ${sign({})}`): Promise<HiveAuditPage> => {
  const response = await fetch(`${url}/v1/audit/export${query}`, { headers: { Authorization: authorization } });
  expect(response.status).toBe(200);
  expect(response.headers.get('cache-control')).toBe('no-store');
  const body: unknown = await response.json();
  expect(validateHiveAuditPage(body, { strict: true }).ok).toBe(true);
  return body as HiveAuditPage;
};
const recall = (url: string, authorization: string) => {
  const request = fixture();
  return fetch(url + '/v1/recall', { method: 'POST', headers: { 'Content-Type': 'application/json', Authorization: authorization },
    body: JSON.stringify({ history: request.history, message_ids: ['user-0'] }) });
};

describe('suite audit export', () => {
  it('is absent, and nothing is recorded, without Oathweave', async () => {
    const audit = new AuditTrail();
    const { url } = await serve({}, audit);
    expect((await recall(url, `Bearer ${token}`)).status).toBe(200);
    const response = await fetch(url + '/v1/audit/export', { headers: { Authorization: `Bearer ${token}` } });
    expect([response.status, await response.json()]).toEqual([404, { error: 'NOT_FOUND' }]);
    expect(audit.page({ after: undefined, limit: 200 })).toEqual({ kind: 'page', page: { data: [], nextCursor: null } });
  });

  it('accepts only Oathweave service tokens with emberfold:audit:read', async () => {
    const { url } = await serve({ oathweave });
    const status = async (authorization?: string) =>
      (await fetch(url + '/v1/audit/export', authorization ? { headers: { Authorization: authorization } } : {})).status;
    expect(await status()).toBe(401);
    expect(await status(`Bearer ${token}`)).toBe(401);
    expect(await status(`Bearer ${sign({ permissions: ['emberfold:context'] })}`)).toBe(403);
    expect(await status(`Bearer ${sign({ aud: 'emberfold@srv-a' })}`)).toBe(401);
    expect(await status(`Bearer ${sign({ actorType: 'USER', sub: 'person', client_id: 'browser', sessionId: 'fake' })}`)).toBe(401);
    expect(await status(`Bearer ${sign({})}`)).toBe(200);
    expect(await status(`Bearer ${sign({ permissions: [], scope: 'emberfold:audit:read' })}`)).toBe(200);
    // The audit permission is not the context scope: it cannot call the API.
    expect((await recall(url, `Bearer ${sign({})}`)).status).toBe(403);
  });

  it('honours a per-server audience from the configuration', async () => {
    const { url } = await serve({ oathweave: { ...oathweave, audience: 'emberfold@srv-a' } });
    expect((await fetch(url + '/v1/audit/export', { headers: { Authorization: `Bearer ${sign({})}` } })).status).toBe(401);
    await exportPage(url, '', `Bearer ${sign({ aud: 'emberfold@srv-a' })}`);
  });

  it('records the configuration, API use by caller and refused requests, never bodies or tokens', async () => {
    const { url } = await serve({ oathweave });
    expect((await recall(url, `Bearer ${token}`)).status).toBe(200);
    expect((await recall(url, `Bearer ${sign({ sub: 'ardent-example', client_id: 'ardent-example', permissions: ['emberfold:context'] })}`)).status).toBe(200);
    expect((await recall(url, 'Bearer not-a-real-credential-value')).status).toBe(401);
    expect((await recall(url, `Bearer ${sign({ sub: 'other-client', client_id: 'other-client', permissions: ['memory:read'] })}`)).status).toBe(403);

    const page = await exportPage(url);
    expect(page.data.map(record => record.action)).toEqual(['config.load', 'context.recall', 'context.recall', 'request.denied', 'request.denied']);
    const [config, staticCall, serviceCall, unknown, forbidden] = page.data;
    expect(config).toMatchObject({ actor: { type: 'system', id: 'emberfold' }, target: { type: 'config' },
      details: { audience: 'emberfold', scope: 'emberfold:context', providers: 0 } });
    expect(config!.details['config_sha256']).toMatch(/^[a-f0-9]{64}$/);
    expect(staticCall).toMatchObject({ outcome: 'success', actor: { type: 'service', id: 'static-bearer' }, target: { type: 'operation', id: '/v1/recall' },
      details: { auth: 'static', status: 200 } });
    expect(serviceCall).toMatchObject({ actor: { type: 'service', id: 'ardent-example' }, details: { auth: 'oathweave', client_id: 'ardent-example' } });
    expect(unknown).toMatchObject({ outcome: 'failure', actor: { id: 'unknown' }, details: { status: 401, error: 'UNAUTHORIZED', operation: '/v1/recall' } });
    expect(forbidden).toMatchObject({ outcome: 'failure', actor: { id: 'other-client' }, details: { status: 403, error: 'FORBIDDEN' } });
    const text = JSON.stringify(page);
    for (const secret of [token, 'not-a-real-credential-value', fixture().history[0]!.content as string]) expect(text).not.toContain(secret);
    expect(page.data.every(record => record.id.startsWith('emberfold:audit:') && record.product === 'emberfold')).toBe(true);
  });

  it('pages with an opaque cursor, and answers 410 with where to resume for a cursor from an earlier start', async () => {
    const audit = new AuditTrail({ boot: 'aaaaaaaaaaaa' });
    const { url, logs } = await serve({ oathweave }, audit);
    for (let index = 0; index < 3; index++) await recall(url, `Bearer ${token}`);
    const first = await exportPage(url, '?limit=2');
    expect(first.data).toHaveLength(2);
    const rest = await exportPage(url, `?after=${first.nextCursor}`);
    expect(rest.data.map(record => record.action)).toEqual(['context.recall', 'context.recall']);
    expect(await exportPage(url, `?after=${rest.nextCursor}`)).toEqual({ data: [], nextCursor: null });

    const restarted = new AuditTrail({ boot: 'bbbbbbbbbbbb' });
    const second = await serve({ oathweave }, restarted);
    const gone = await fetch(`${second.url}/v1/audit/export?after=${rest.nextCursor}`, { headers: { Authorization: `Bearer ${sign({})}` } });
    expect(gone.status).toBe(410);
    const expired = await gone.json() as { code: string; reason: string; earliest_available_cursor: string };
    expect(expired).toMatchObject({ code: 'CURSOR_EXPIRED', reason: 'restarted' });
    const after = await exportPage(second.url, `?after=${expired.earliest_available_cursor}`);
    expect(after.data.map(record => record.action)).toEqual(['config.load']);
    expect(after.data[0]!.id).toBe('emberfold:audit:bbbbbbbbbbbb.1');
    expect(second.logs).toContainEqual(expect.objectContaining({ event: 'audit_export_gap' }));
    expect(logs).not.toContainEqual(expect.objectContaining({ event: 'audit_export_gap' }));
    const ahead = Buffer.from(JSON.stringify({ i: 'aaaaaaaaaaaa.99' })).toString('base64url');
    for (const query of ['?after=not-a-cursor', '?limit=0', `?after=${Buffer.from(JSON.stringify({ i: 4 })).toString('base64url')}`, `?after=${ahead}`]) {
      const response = await fetch(`${url}/v1/audit/export${query}`, { headers: { Authorization: `Bearer ${sign({})}` } });
      expect([query, response.status]).toEqual([query, 400]);
    }
  });
});

describe('audit trail', () => {
  const data = (result: ReturnType<AuditTrail['page']>) => {
    if (result.kind !== 'page') throw new Error(`expected a page, got ${result.kind}`);
    return result.page.data;
  };
  it('keeps the newest records only and refuses a cursor that would skip the ones pushed out', () => {
    const trail = new AuditTrail({ retained: 3, boot: 'cccccccccccc' });
    for (let index = 0; index < 5; index++) trail.record('context.recall', 'success', { type: 'service', id: 'static-bearer' }, {});
    expect(data(trail.page({ after: undefined, limit: 200 })).map(record => record.id))
      .toEqual(['emberfold:audit:cccccccccccc.3', 'emberfold:audit:cccccccccccc.4', 'emberfold:audit:cccccccccccc.5']);
    const expired = trail.page({ after: { id: 'cccccccccccc.1' }, limit: 200 });
    expect(expired).toMatchObject({ kind: 'expired', reason: 'retention' });
    // Resuming where it says, the next page starts at the oldest record kept.
    const resume = decodeAuditCursor((expired as { earliestCursor: string }).earliestCursor)!;
    expect(resume).toEqual({ id: 'cccccccccccc.2' });
    expect(data(trail.page({ after: resume, limit: 1 })).map(record => record.id)).toEqual(['emberfold:audit:cccccccccccc.3']);
    expect(trail.page({ after: { id: 'cccccccccccc.6' }, limit: 200 })).toEqual({ kind: 'invalid' });
  });

  it('resumes at the first retained record when retention has advanced since a restart', () => {
    const trail = new AuditTrail({ retained: 1, boot: 'cccccccccccc' });
    trail.record('config.load', 'success', { type: 'service', id: 'static-bearer' }, {});
    trail.record('context.recall', 'success', { type: 'service', id: 'static-bearer' }, {});
    const expired = trail.page({ after: { id: 'aaaaaaaaaaaa.7' }, limit: 200 });
    if (expired.kind !== 'expired') throw new Error(`expected expiration, got ${expired.kind}`);
    expect(expired.reason).toBe('restarted');
    const after = decodeAuditCursor(expired.earliestCursor)!;
    expect(data(trail.page({ after, limit: 200 })).map(record => record.id)).toEqual(['emberfold:audit:cccccccccccc.2']);
  });

  it('records at most a minute\'s share of refusals and counts the rest on the next one', () => {
    let now = 1_000_000;
    const trail = new AuditTrail({ now: () => now });
    for (let index = 0; index < AUDIT_REFUSALS_PER_MINUTE + 25; index++) trail.refused({ type: 'service', id: 'unknown' }, { status: 401 });
    now += 60_000;
    trail.refused({ type: 'service', id: 'unknown' }, { status: 401 });
    const records = data(trail.page({ after: undefined, limit: 200 }));
    expect(records).toHaveLength(AUDIT_REFUSALS_PER_MINUTE + 1);
    expect(records.at(-1)!.details).toMatchObject({ suppressed: 25 });
  });

  it('records the refusals left out at the next export read when the flood stops', () => {
    const trail = new AuditTrail({ now: () => 1_000_000 });
    for (let index = 0; index < AUDIT_REFUSALS_PER_MINUTE + 7; index++) trail.refused({ type: 'service', id: 'unknown' }, { status: 401 });
    const records = data(trail.page({ after: undefined, limit: 200 }));
    expect(records).toHaveLength(AUDIT_REFUSALS_PER_MINUTE + 1);
    expect(records.at(-1)).toMatchObject({ action: 'request.denied', outcome: 'failure', details: { suppressed: 7, error: 'REFUSALS_NOT_RECORDED' } });
    // Counted once only.
    expect(data(trail.page({ after: undefined, limit: 200 }))).toHaveLength(AUDIT_REFUSALS_PER_MINUTE + 1);
  });
});
