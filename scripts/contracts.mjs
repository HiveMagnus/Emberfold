import { readFile, writeFile, mkdir } from 'node:fs/promises';
import { z } from 'zod';
import { PrepareRequestSchema, PrepareResultSchema, CheckpointSchema, PolicySchema, ValidationRequestSchema, RecallRequestSchema, AttentionManifestSchema } from '../packages/core/dist/index.js';

const schemas = { PrepareRequest: PrepareRequestSchema, PrepareResult: PrepareResultSchema, Checkpoint: CheckpointSchema, Policy: PolicySchema,
  ValidationRequest: ValidationRequestSchema, RecallRequest: RecallRequestSchema };
const documents = Object.fromEntries(Object.entries(schemas).map(([name, schema]) => [`contracts/${name}.schema.json`, z.toJSONSchema(schema, { target: 'draft-2020-12', io: 'input' })]));
// Library-only output of `fitWithManifest` (compat entry); not part of the HTTP API.
documents['contracts/AttentionManifest.schema.json'] = z.toJSONSchema(AttentionManifestSchema, { target: 'draft-2020-12', io: 'output' });
const paths = {};
const validation = { type: 'object', properties: { valid: { const: true }, checkpoint_id: { type: 'string' } }, required: ['valid', 'checkpoint_id'] };
const recall = { type: 'object', properties: { messages: { type: 'array', items: { $ref: '#/components/schemas/RecallRequest/properties/history/items' } } }, required: ['messages'] };
for (const [path, request, response] of [['/v1/prepare', 'PrepareRequest', 'PrepareResult'], ['/v1/checkpoints/rebuild', 'PrepareRequest', 'PrepareResult'], ['/v1/checkpoints/validate', 'ValidationRequest', validation], ['/v1/recall', 'RecallRequest', recall]]) {
  paths[path] = { post: { security: [{ bearerAuth: [] }], requestBody: { required: true, content: { 'application/json': { schema: { $ref: `#/components/schemas/${request}` } } } },
    responses: { 200: { description: 'Validated result', content: { 'application/json': { schema: typeof response === 'string' ? { $ref: `#/components/schemas/${response}` } : response } } },
      400: { description: 'Malformed JSON or schema' }, 401: { description: 'Unauthorized' }, 403: { description: 'Browser origin rejected' },
      413: { description: 'Request too large' }, 415: { description: 'JSON required' }, 422: { description: 'Context cannot be prepared' }, 429: { description: 'Overloaded' }, 504: { description: 'Deadline exceeded' } } } };
}
for (const path of ['/healthz', '/readyz', '/health/live', '/health/ready']) paths[path] = { get: { responses: { 200: { description: 'Service metadata' }, 503: { description: 'Service is draining' } } } };
paths['/metrics'] = { get: { security: [{ bearerAuth: [] }], responses: { 200: { description: 'Prometheus text exposition format', content: { 'text/plain': { schema: { type: 'string' } } } }, 401: { description: 'Unauthorized' } } } };
// Suite audit export (HiveAuditRecord v1, shared with the suite through @hivemagnus/hive-common/audit). Only when Oathweave is configured.
paths['/v1/audit/export'] = { get: { security: [{ bearerAuth: [] }], description: 'HiveAuditRecord v1 pages, oldest first, for Oathweave service tokens with emberfold:audit:read. Present only when Oathweave is configured.',
  parameters: [{ name: 'after', in: 'query', required: false, schema: { type: 'string', pattern: '^[A-Za-z0-9._~:-]{1,512}$' } }, { name: 'limit', in: 'query', required: false, schema: { type: 'integer', minimum: 1, maximum: 200, default: 100 } }],
  responses: { 200: { description: 'One page: `data` (HiveAuditRecord v1) and `nextCursor`, null once caught up', content: { 'application/json': { schema: { type: 'object',
    properties: { data: { type: 'array', maxItems: 200, items: { type: 'object' } }, nextCursor: { type: ['string', 'null'] } }, required: ['data', 'nextCursor'] } } } },
    400: { description: 'Invalid query, or a cursor this export never issued or past the newest record' }, 401: { description: 'Unauthorized' }, 403: { description: 'emberfold:audit:read required' }, 404: { description: 'Oathweave not configured' },
    410: { description: 'CURSOR_EXPIRED: records before the cursor were lost (restart or retention); earliest_available_cursor says where to resume' }, 503: { description: 'Key discovery unavailable' } } } };
documents['contracts/openapi.json'] = { openapi: '3.1.0', info: { title: 'Emberfold', version: JSON.parse(await readFile('package.json', 'utf8')).version }, paths,
  components: { securitySchemes: { bearerAuth: { type: 'http', scheme: 'bearer' } }, schemas: Object.fromEntries(Object.entries(schemas).map(([name, schema]) => [name, z.toJSONSchema(schema, { target: 'draft-2020-12', io: name === 'PrepareResult' ? 'output' : 'input' })])) } };
await mkdir('contracts', { recursive: true });
for (const [path, document] of Object.entries(documents)) {
  const content = JSON.stringify(document, null, 2) + '\n';
  if (process.argv.includes('--write')) await writeFile(path, content);
  else if (await readFile(path, 'utf8') !== content) throw new Error(`Stale contract: ${path}`);
}
console.log(`Validated ${Object.keys(documents).length} contract documents`);
