import { randomBytes } from 'node:crypto';
import {
  auditExportPage,
  auditRecordId,
  encodeAuditCursor,
  type AuditExportQuery,
  type HiveAuditPage,
  type HiveAuditRecord,
  type HiveAuditScalar,
} from '@hivemagnus/hive-common/audit';

/** The suite audit export (HiveAuditRecord v1) Cindertrace's collector reads. */
export const AUDIT_EXPORT_PATH = '/v1/audit/export';
/** The permission (or scope) an Oathweave service token needs to read the export. */
export const AUDIT_READ_PERMISSION = 'emberfold:audit:read';
/** Records kept in memory; the oldest go first. */
export const AUDIT_RETAINED_RECORDS = 10_000;
/** Refused requests recorded per minute; the rest are counted on the next one recorded. */
export const AUDIT_REFUSALS_PER_MINUTE = 60;
const PRODUCT = 'emberfold';

type Actor = HiveAuditRecord['actor'];
type Entry = { seq: number; record: HiveAuditRecord };
type Details = Record<string, HiveAuditScalar>;
/** What an export read gets: a page, or why not. */
export type AuditTrailPage =
  | { kind: 'page'; page: HiveAuditPage }
  | { kind: 'expired'; reason: 'restarted' | 'retention'; earliestCursor: string }
  | { kind: 'invalid' };

/**
 * Emberfold's audit trail: what it does for whom, in memory. Emberfold keeps no state of its own,
 * so the trail starts again at every start, under a new boot ID. Record IDs and cursors carry the
 * boot ID. Records the collector had not read before a restart are gone, as are records past the
 * newest {@link AUDIT_RETAINED_RECORDS}; a cursor that would skip any gets `410` with the cursor to
 * resume from (for a restart, the new trail's beginning, its `config.load` record).
 */
export class AuditTrail {
  readonly boot: string;
  readonly #entries: Entry[] = [];
  readonly #retained: number;
  readonly #now: () => number;
  #seq = 0;
  /** The highest sequence no longer kept: a cursor below it would skip records. */
  #floor = 0;
  #window = { start: 0, recorded: 0, suppressed: 0 };

  constructor(options: { retained?: number; now?: () => number; boot?: string } = {}) {
    this.boot = options.boot ?? randomBytes(6).toString('hex');
    if (!/^[a-f0-9]{12}$/.test(this.boot)) throw new Error('Audit boot ID must be 12 lowercase hex characters');
    this.#retained = options.retained ?? AUDIT_RETAINED_RECORDS;
    this.#now = options.now ?? Date.now;
  }

  /** Append one record. */
  record(action: string, outcome: HiveAuditRecord['outcome'], actor: Actor, details: Details, target?: HiveAuditRecord['target']): void {
    const seq = ++this.#seq;
    this.#entries.push({ seq, record: {
      id: auditRecordId(PRODUCT, `${this.boot}.${seq}`), product: PRODUCT, occurredAt: new Date(this.#now()).toISOString(),
      action, outcome, actor, ...(target ? { target } : {}), details,
    } });
    if (this.#entries.length > this.#retained) {
      const dropped = this.#entries.splice(0, this.#entries.length - this.#retained);
      this.#floor = Math.max(this.#floor, dropped.at(-1)!.seq);
    }
  }

  /**
   * Record a refused request, at most {@link AUDIT_REFUSALS_PER_MINUTE} a minute so a flood of bad
   * credentials cannot push real records out of the trail. The ones left out are counted
   * (`suppressed`) on the next refusal recorded, or on a record of their own at the next export
   * read, so a count is never lost when a flood stops.
   */
  refused(actor: Actor, details: Details): void {
    const now = this.#now();
    if (now - this.#window.start >= 60_000) this.#window = { start: now, recorded: 0, suppressed: this.#window.suppressed };
    if (this.#window.recorded >= AUDIT_REFUSALS_PER_MINUTE) { this.#window.suppressed++; return; }
    this.#window.recorded++;
    const suppressed = this.#window.suppressed;
    this.#window.suppressed = 0;
    this.record('request.denied', 'failure', actor, suppressed ? { ...details, suppressed } : details);
  }

  /** Record the refusals left out since the last one recorded, if any. */
  flushSuppressed(): void {
    const suppressed = this.#window.suppressed;
    if (!suppressed) return;
    this.#window.suppressed = 0;
    this.record('request.denied', 'failure', { type: 'service', id: 'unknown' }, { suppressed, error: 'REFUSALS_NOT_RECORDED' });
  }

  /**
   * One export page, oldest first. The export never skips records silently: a cursor from an
   * earlier start (`restarted`), or one older than the records still kept (`retention`), is
   * `expired`, with the cursor to resume from, and the caller answers 410. A cursor this export
   * never issued, or one past the newest record, is `invalid` (400).
   */
  page(query: AuditExportQuery): AuditTrailPage {
    this.flushSuppressed();
    let after = 0;
    if (query.after) {
      const match = typeof query.after.id === 'string' && query.after.at === undefined ? /^([a-f0-9]{12})\.(\d{1,15})$/.exec(query.after.id) : null;
      if (!match) return { kind: 'invalid' };
      if (match[1] !== this.boot) return { kind: 'expired', reason: 'restarted', earliestCursor: this.#cursor(0) };
      after = Number(match[2]);
      if (after > this.#seq) return { kind: 'invalid' };
      if (after < this.#floor) return { kind: 'expired', reason: 'retention', earliestCursor: this.#cursor(this.#floor) };
    }
    const start = this.#entries.findIndex(entry => entry.seq > after);
    const rows = start === -1 ? [] : this.#entries.slice(start, start + query.limit);
    return { kind: 'page', page: auditExportPage(rows, { limit: query.limit, toRecord: entry => entry.record,
      position: entry => ({ id: `${this.boot}.${entry.seq}` }) }) };
  }

  #cursor(seq: number): string {
    return encodeAuditCursor({ id: `${this.boot}.${seq}` });
  }
}
