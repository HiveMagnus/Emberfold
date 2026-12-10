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

/**
 * Emberfold's audit trail: what it does for whom, in memory. Emberfold keeps no state of its own,
 * so the trail starts again at every start, under a new boot ID. Record IDs and cursors carry the
 * boot ID: a cursor from an earlier start reads the new trail from its beginning, which opens with
 * the `config.load` record of that start. Records the collector had not read before a restart are
 * gone, as are records past the newest {@link AUDIT_RETAINED_RECORDS}.
 */
export class AuditTrail {
  readonly boot: string;
  readonly #entries: Entry[] = [];
  readonly #retained: number;
  readonly #now: () => number;
  #seq = 0;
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
    if (this.#entries.length > this.#retained) this.#entries.splice(0, this.#entries.length - this.#retained);
  }

  /**
   * Record a refused request, at most {@link AUDIT_REFUSALS_PER_MINUTE} a minute so a flood of bad
   * credentials cannot push real records out of the trail. The first one recorded after a full
   * minute carries how many were left out (`suppressed`).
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

  /** Where a page starts: after `seq` of this start (0: its beginning); undefined for a cursor never issued. */
  #after(query: AuditExportQuery): { seq: number; earlierStart: boolean } | undefined {
    if (!query.after) return { seq: 0, earlierStart: false };
    const match = typeof query.after.id === 'string' && query.after.at === undefined ? /^([a-f0-9]{12})\.(\d{1,15})$/.exec(query.after.id) : null;
    if (!match) return undefined;
    return match[1] === this.boot ? { seq: Number(match[2]), earlierStart: false } : { seq: 0, earlierStart: true };
  }

  /**
   * One export page, oldest first. Undefined for a cursor this export never issued. `onGap` is
   * called when the cursor names records that are no longer kept (an earlier start, or records
   * pushed out of the trail).
   */
  page(query: AuditExportQuery, onGap: () => void = () => {}): HiveAuditPage | undefined {
    const position = this.#after(query);
    if (!position) return undefined;
    const after = position.seq;
    const oldest = this.#entries[0]?.seq;
    if (position.earlierStart || (oldest !== undefined && after < oldest - 1)) onGap();
    const start = this.#entries.findIndex(entry => entry.seq > after);
    const rows = start === -1 ? [] : this.#entries.slice(start, start + query.limit);
    return auditExportPage(rows, { limit: query.limit, toRecord: entry => entry.record,
      position: entry => ({ id: `${this.boot}.${entry.seq}` }), encodeCursor: encodeAuditCursor });
  }
}
