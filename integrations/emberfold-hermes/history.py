"""A local index of Hermes's stored messages and of those a checkpoint covers without listing them.

Hermes keeps every original. This file holds only message IDs, positions, sizes, call names and digests, never
conversation text, and can be rebuilt from the stored messages at any time."""
import hashlib
import logging
import math
import os
import sqlite3
from contextlib import contextmanager

from .protocol import EmberfoldError

VERSION = 1
PAGE = 5000
ROLES = frozenset(("user", "assistant", "tool", "system"))
GAP = 16  # Unneeded rows worth reading to save another query.
EMPTY = {"count": 0, "digest": "0" * 64}
TABLES = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT) WITHOUT ROWID;
CREATE TABLE rows(uid TEXT PRIMARY KEY, pos INTEGER NOT NULL, role TEXT NOT NULL, bytes INTEGER NOT NULL,
  request TEXT, owner TEXT, calls INTEGER NOT NULL, terms TEXT, uncertain INTEGER NOT NULL) WITHOUT ROWID;
CREATE UNIQUE INDEX rows_pos ON rows(pos);
CREATE INDEX rows_owner ON rows(owner) WHERE owner IS NOT NULL;
CREATE INDEX rows_calls ON rows(pos) WHERE calls > 0;
CREATE INDEX rows_uncertain ON rows(pos) WHERE uncertain = 1;
CREATE TABLE calls(id TEXT PRIMARY KEY, uid TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE blocks(digest TEXT PRIMARY KEY, parent TEXT NOT NULL, count INTEGER NOT NULL, verified INTEGER NOT NULL) WITHOUT ROWID;
CREATE TABLE entries(uid TEXT NOT NULL, block TEXT NOT NULL, sha256 TEXT NOT NULL, PRIMARY KEY(uid, block)) WITHOUT ROWID;
CREATE TABLE details(id TEXT PRIMARY KEY, terms TEXT NOT NULL, uids TEXT NOT NULL) WITHOUT ROWID;
"""
logger = logging.getLogger(__name__)


class Stale(Exception):
    """A stored row is no longer where the index found it."""


def total(digest, entries):
    """A digest of a set of messages that can grow without reading its earlier members."""
    value = int(digest, 16)
    for uid, sha in entries:
        value += int.from_bytes(hashlib.sha256((uid + "\0" + sha).encode("utf-8")).digest(), "big")
    return format(value % (1 << 256), "064x")


def chunks(values, size=400):
    values = list(values)
    return (values[start:start + size] for start in range(0, len(values), size))


def marks(values):
    return ",".join("?" * len(values))


class IndexFailed(EmberfoldError):
    """The index failed while it was in use. The same work can be done again with one in memory."""


def damaged(error):
    return isinstance(error, sqlite3.Error) and (not isinstance(error, sqlite3.OperationalError) or str(error).startswith("no such "))


def discard(path):
    """Everything in the file can be derived again from the stored messages."""
    for suffix in ("", "-journal", "-wal", "-shm"):
        try:
            path.with_name(path.name + suffix).unlink(missing_ok=True)
        except OSError:
            pass


@contextmanager
def open_history(path, read, describe):
    """Yields an up-to-date index. A damaged file is rebuilt. One that cannot be used is replaced for this operation by one in memory."""
    history = None
    for attempt in (path, path, None) if path else (None,):
        try:
            history = History(attempt, read, describe)
            history.refresh()
            break
        except (sqlite3.Error, OSError) as error:
            if history:
                history.close()
                history = None
            if attempt is None:
                raise EmberfoldError("STORAGE_UNAVAILABLE: the history index cannot be used") from None
            if damaged(error):
                discard(path)
            logger.warning("Emberfold history index is being rebuilt (%s)", type(error).__name__)
    try:
        yield history
    except sqlite3.Error as error:
        logger.warning("Emberfold history index failed (%s)", type(error).__name__)
        if path and damaged(error):
            discard(path)
        raise IndexFailed("STORAGE_UNAVAILABLE: the history index cannot be used") from None
    finally:
        history.close()


class History:
    def __init__(self, path, read, describe):
        self.read = read
        self.describe = describe
        if path is not None:
            os.close(os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600))
        self.db = sqlite3.connect(":memory:" if path is None else path, timeout=5, isolation_level=None, check_same_thread=False)
        try:
            with self.change():
                version = self.db.execute("PRAGMA user_version").fetchone()[0]
                if version not in (0, VERSION):
                    raise sqlite3.DatabaseError("unknown index version")
                if version == 0:
                    for statement in TABLES.split(";"):
                        self.db.execute(statement)
                    self.db.execute(f"PRAGMA user_version={VERSION}")
        except BaseException:
            self.db.close()
            raise

    def close(self):
        self.db.close()

    @contextmanager
    def change(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    def note(self, key, value=None):
        if value is not None:
            self.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, str(value)))
            return str(value)
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row and row[0]

    # -- stored messages -----------------------------------------------------------------
    @staticmethod
    def _key(row):
        return str(row.get("id") or "") + ":" + str(row.get("message_uid") or "")

    def refresh(self):
        """Adds the rows stored since the last look. Every message counts once, at its first stored copy."""
        while True:
            with self.change():
                seen = int(self.note("rows") or 0)
                # Read the last known row again. A shifted one shows that earlier rows were deleted.
                page = self.read(max(0, seen - 1), PAGE)
                more = len(page) == PAGE
                if seen:
                    if not page or self._key(page[0]) != self.note("last"):
                        self.reset()
                        continue
                    page = page[1:]
                request = self.note("request") or None
                for pos, row in enumerate(page, seen):
                    uid = row.get("message_uid")
                    role = row.get("role")
                    if row.get("_compressed_summary") or not isinstance(uid, str) or not uid or role not in ROLES:
                        continue
                    size, calls, terms, uncertain = self.describe(row)
                    owner = None
                    if role == "user":
                        request = uid
                    elif role == "tool" and row.get("tool_call_id"):
                        found = self.db.execute("SELECT uid FROM calls WHERE id=?", (row["tool_call_id"],)).fetchone()
                        owner = found and found[0]
                    added = self.db.execute("INSERT OR IGNORE INTO rows VALUES(?,?,?,?,?,?,?,?,?)", (
                        uid, pos, role, size, request, owner, len(calls), terms, int(uncertain))).rowcount
                    if added:
                        self.db.executemany("INSERT OR REPLACE INTO calls VALUES(?,?)", [(call, uid) for call in calls])
                if page:
                    self.note("rows", seen + len(page))
                    self.note("last", self._key(page[-1]))
                    self.note("request", request or "")
            if not more:
                return

    def reset(self):
        """Forgets positions only. The ledger of covered messages does not depend on them."""
        for table in ("rows", "calls", "meta WHERE key IN ('rows','last','request')"):
            self.db.execute("DELETE FROM " + table)

    def rows(self, uids, columns="pos"):
        found = {}
        for part in chunks(set(uids)):
            for row in self.db.execute(f"SELECT uid,{columns} FROM rows WHERE uid IN ({marks(part)})", part):
                found[row[0]] = row[1] if len(row) == 2 else row[1:]
        return found

    def in_order(self, uids):
        positions = self.rows(uids)
        return sorted(positions, key=positions.get)

    def opening(self, count):
        return [row[0] for row in self.db.execute("SELECT uid FROM rows WHERE role!='system' ORDER BY pos LIMIT ?", (count,))]

    def first_copies(self, uids):
        """The original messages by ID, in stored order. IDs that Hermes never stored are left out."""
        try:
            return self._read(uids)
        except Stale:
            with self.change():
                self.reset()
            self.refresh()
            try:
                return self._read(uids)
            except Stale:
                raise EmberfoldError("SOURCE_UNAVAILABLE: stored messages changed while they were read") from None

    def _read(self, uids):
        wanted = sorted((pos, uid) for uid, pos in self.rows(uids).items())
        found = {}
        while wanted:
            start = wanted[0][0]
            count = 1
            while count < len(wanted) and wanted[count][0] - wanted[count - 1][0] <= GAP and wanted[count][0] - start < PAGE:
                count += 1
            page = self.read(start, wanted[count - 1][0] - start + 1)
            for pos, uid in wanted[:count]:
                row = page[pos - start] if pos - start < len(page) else {}
                if row.get("message_uid") != uid or row.get("_compressed_summary"):
                    raise Stale()
                found[uid] = row
            wanted = wanted[count:]
        return found

    def closure(self, uids, last=None):
        """The given messages with every call and result they belong to, in stored order.
        With `last`, only messages stored up to that one count, so a result that arrives later changes nothing."""
        known = self.rows(uids, "pos,owner,calls")
        if len(known) != len(set(uids)):
            raise EmberfoldError("SOURCE_UNAVAILABLE: original checkpoint sources are missing")
        owners = {owner or uid for uid, (_, owner, calls) in known.items() if owner or calls}
        positions = {uid: row[0] for uid, row in known.items()}
        positions.update(self.rows(owners))
        for part in chunks(owners):
            positions.update(self.db.execute(f"SELECT uid,pos FROM rows WHERE owner IN ({marks(part)})", part))
        end = math.inf if last is None else positions.get(last, math.inf)
        return sorted((uid for uid, pos in positions.items() if pos <= end), key=positions.get)

    def transaction(self, uid):
        """A call with all of its results as (position, terms, IDs). None while one is missing or there are too many."""
        row = self.db.execute("SELECT owner FROM rows WHERE uid=?", (uid,)).fetchone()
        call = self.db.execute("SELECT uid,pos,terms,calls FROM rows WHERE uid=? AND calls>0", (row and row[0] or uid,)).fetchone()
        if not call:
            return None
        results = [row[0] for row in self.db.execute("SELECT uid FROM rows WHERE owner=? ORDER BY pos", (call[0],))]
        return (call[1], call[2], [call[0], *results]) if len(results) == call[3] < 32 else None

    def newest_calls(self):
        return (row[0] for row in self.db.execute("SELECT uid FROM rows WHERE calls>0 ORDER BY pos DESC").fetchall())

    def uncertain(self):
        return self.db.execute("SELECT uid,owner FROM rows WHERE uncertain=1 ORDER BY pos").fetchall()

    # -- covered messages ----------------------------------------------------------------
    def blocks(self, sealed):
        """The blocks that lead to this digest. None when the ledger does not hold all of them."""
        found, digest = set(), sealed["digest"]
        while digest != EMPTY["digest"]:
            row = self.db.execute("SELECT parent FROM blocks WHERE digest=?", (digest,)).fetchone()
            if row is None or digest in found:
                return None
            found.add(digest)
            digest = row[0]
        return found

    def sealed(self, uids, blocks):
        """The content digest of each of these messages that the given blocks cover. None where a recovery could not prove it."""
        found = {}
        for part in chunks(set(uids)):
            for uid, block, sha, verified in self.db.execute(
                    f"SELECT uid,block,sha256,verified FROM entries JOIN blocks ON block=digest WHERE uid IN ({marks(part)})", part):
                if block in blocks:
                    found[uid] = sha if verified else None
        return found

    def newest_sealed(self, blocks, limit, count=9000):
        """The newest covered messages that together stay within a number of bytes."""
        found = []
        last = self.db.execute("SELECT MAX(pos) FROM rows").fetchone()[0] or 0
        for start in range(last, -1, -400):
            page = self.db.execute("SELECT uid,bytes FROM rows WHERE pos<=? AND pos>? ORDER BY pos DESC", (start, start - 400)).fetchall()
            covered = self.sealed([uid for uid, _ in page], blocks)
            for uid, size in page:
                if uid in covered:
                    limit -= size
                    if limit < 0 or len(found) >= count:
                        return found
                    found.append(uid)
        return found

    def seal(self, parent, entries):
        """Records more covered messages. A candidate Hermes never commits leaves an unused block behind, nothing else."""
        if not entries:
            return dict(parent)
        sealed = {"count": parent["count"] + len(entries), "digest": total(parent["digest"], entries)}
        self._store(sealed, parent["digest"], entries, True)
        return sealed

    def _store(self, sealed, parent, entries, verified):
        with self.change():
            self.db.execute("DELETE FROM entries WHERE block=?", (sealed["digest"],)) if not verified else None
            self.db.execute("INSERT OR REPLACE INTO blocks VALUES(?,?,?,?)", (sealed["digest"], parent, sealed["count"], int(verified)))
            self.db.executemany("INSERT OR REPLACE INTO entries VALUES(?,?,?)", [(uid, sealed["digest"], sha) for uid, sha in entries])

    def recover(self, sealed, live, content_digest):
        """Finds the covered messages again from Hermes's own record of what it archived, and proves the result by digest."""
        entries, state, offset = {}, {}, 0
        end = self.rows([sealed["last"]]).get(sealed["last"], math.inf) if sealed.get("last") else math.inf
        while True:
            page = self.read(offset, PAGE)
            for pos, row in enumerate(page, offset):
                uid = row.get("message_uid")
                if row.get("_compressed_summary") or not uid or uid in live or row.get("role") not in ROLES - {"system"}:
                    continue
                if uid not in entries:
                    if pos > end:
                        continue
                    entries[uid] = content_digest(row)
                # The newest copy tells what became of a message. An undone one is neither active nor compacted,
                # and an active one outside the conversation belongs to an earlier session of the same lineage.
                state[uid] = bool(row.get("compacted", 1) or row.get("active"))
            offset += len(page)
            if len(page) < PAGE:
                break
        found = [(uid, sha) for uid, sha in entries.items() if state[uid]]
        verified = len(found) == sealed["count"] and total(EMPTY["digest"], found) == sealed["digest"]
        if not verified:
            logger.warning("Emberfold rebuilt its record of covered messages without an exact match")
        self._store(sealed, EMPTY["digest"], found, verified)
        return verified

    def details(self, ids=None, add=()):
        if add:
            with self.change():
                self.db.executemany("INSERT OR REPLACE INTO details VALUES(?,?,?)", [(key, terms, "\n".join(uids)) for key, terms, uids in add])
        found = {}
        for part in chunks(ids or ()):
            for key, terms, uids in self.db.execute(f"SELECT id,terms,uids FROM details WHERE id IN ({marks(part)})", part):
                found[key] = (terms, uids.split("\n"))
        return found
