"""SQLite persistence shared by all replicas (WAL, one writer at a time).

Design notes (see docs/DESIGN.md):
  * publish  = ONE INSERT. A reader sees either version N or N+1, never a mix.
  * claims   = state machine HELD -> COMMITTED | RELEASED | EXPIRED, guarded by
               a partial UNIQUE index, mutated only under BEGIN IMMEDIATE.
"""
from __future__ import annotations
import json
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS rulesets(
  version INTEGER PRIMARY KEY AUTOINCREMENT, hash TEXT NOT NULL,
  body TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS quotes(
  id TEXT PRIMARY KEY, created_at REAL NOT NULL, customer_id TEXT,
  version INTEGER NOT NULL, cart TEXT NOT NULL, ctx TEXT NOT NULL,
  result TEXT NOT NULL, parent TEXT);
CREATE TABLE IF NOT EXISTS claims(
  id INTEGER PRIMARY KEY AUTOINCREMENT, customer_id TEXT NOT NULL,
  rule_id TEXT NOT NULL, quote_id TEXT NOT NULL, status TEXT NOT NULL,
  held_until REAL, committed_at REAL, window_days INTEGER NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS one_live_claim
  ON claims(customer_id, rule_id) WHERE status IN ('HELD','COMMITTED');
CREATE INDEX IF NOT EXISTS claims_quote ON claims(quote_id);
"""
DAY = 86400.0


class Store:
    def __init__(self, path: str):
        self.path = path
        self._local = threading.local()
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        boot = self._conn()
        boot.execute("PRAGMA journal_mode=WAL")      # persistent property of the DB file
        boot.close()
        with self.tx() as c:
            for stmt in SCHEMA.strip().split(";"):
                if stmt.strip():
                    c.execute(stmt)

    def _conn(self):
        c = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        c.execute("PRAGMA synchronous=NORMAL")
        c.row_factory = sqlite3.Row
        return c

    def _thread_conn(self):
        """One connection per worker thread, reused across requests. Opening a connection
        and running PRAGMAs on every call was a visible share of a 10 ms quote. SQLite
        connections must not be shared between threads, hence thread-local."""
        c = getattr(self._local, "c", None)
        if c is None:
            c = self._local.c = self._conn()
        return c

    @contextmanager
    def tx(self):
        c = self._thread_conn()
        try:
            c.execute("BEGIN IMMEDIATE")
            yield c
            c.execute("COMMIT")
        except BaseException:
            try:
                c.execute("ROLLBACK")
            except sqlite3.Error:        # BEGIN itself failed (lock timeout): nothing to roll back
                pass
            raise

    @contextmanager
    def read(self):
        yield self._thread_conn()        # autocommit: each SELECT sees a fresh snapshot

    # ---- rulesets ---------------------------------------------------------------
    def publish(self, raw_rules: list, h: str) -> int:
        with self.tx() as c:
            cur = c.execute("INSERT INTO rulesets(hash, body, created_at) VALUES(?,?,?)",
                            (h, json.dumps(raw_rules), time.time()))
            return cur.lastrowid

    def latest_version(self) -> int | None:
        with self.read() as c:
            r = c.execute("SELECT MAX(version) v FROM rulesets").fetchone()
            return r["v"]

    def ruleset(self, version: int):
        with self.read() as c:
            r = c.execute("SELECT * FROM rulesets WHERE version=?", (version,)).fetchone()
            return (json.loads(r["body"]), r["hash"]) if r else None

    # ---- quotes -----------------------------------------------------------------
    def save_quote(self, customer_id, version, cart, ctx, result, parent=None) -> str:
        qid = "Q-" + uuid.uuid4().hex[:12]
        with self.tx() as c:
            c.execute("INSERT INTO quotes VALUES(?,?,?,?,?,?,?,?)",
                      (qid, time.time(), customer_id, version, json.dumps(cart),
                       json.dumps(ctx), json.dumps(result), parent))
        return qid

    def quote(self, qid: str):
        with self.read() as c:
            r = c.execute("SELECT * FROM quotes WHERE id=?", (qid,)).fetchone()
        if not r:
            return None
        d = dict(r)
        for k in ("cart", "ctx", "result"):
            d[k] = json.loads(d[k])
        return d

    def recent_quotes(self, limit: int, since: float | None = None):
        with self.read() as c:
            rows = c.execute("SELECT id, cart, ctx, result FROM quotes WHERE created_at>=? "
                             "ORDER BY created_at DESC LIMIT ?", (since or 0, limit)).fetchall()
        return [(r["id"], json.loads(r["cart"]), json.loads(r["ctx"]), json.loads(r["result"])) for r in rows]

    # ---- once-per-customer-window claims ---------------------------------------
    def blocked_rules(self, customer_id: str) -> list[str]:
        """Rules this customer cannot use right now. ONE indexed query per quote.
        Advisory only: /redeem is what actually reserves an offer."""
        if not customer_id:
            return []
        now = time.time()
        with self.read() as c:
            rows = c.execute("SELECT rule_id, status, held_until, committed_at, window_days "
                             "FROM claims WHERE customer_id=? AND status IN ('HELD','COMMITTED')",
                             (customer_id,)).fetchall()
        return sorted({r["rule_id"] for r in rows
                       if (r["status"] == "HELD" and r["held_until"] > now)
                       or (r["status"] == "COMMITTED" and r["committed_at"] + r["window_days"] * DAY > now)})

    def try_claim(self, customer_id, rule_id, quote_id, window_days, hold_seconds) -> bool:
        """Atomically claim (customer, rule). Exactly one concurrent caller wins."""
        now = time.time()
        with self.tx() as c:
            c.execute("UPDATE claims SET status='EXPIRED' WHERE customer_id=? AND rule_id=? "
                      "AND status='HELD' AND held_until<=?", (customer_id, rule_id, now))
            c.execute("UPDATE claims SET status='EXPIRED' WHERE customer_id=? AND rule_id=? "
                      "AND status='COMMITTED' AND committed_at + window_days*? <= ?",
                      (customer_id, rule_id, DAY, now))
            try:
                c.execute("INSERT INTO claims(customer_id, rule_id, quote_id, status, held_until, window_days) "
                          "VALUES(?,?,?,'HELD',?,?)",
                          (customer_id, rule_id, quote_id, now + hold_seconds, window_days))
                return True
            except sqlite3.IntegrityError:
                # A retry of the same redeem must not lose the offer: the live claim may be ours.
                mine = c.execute("SELECT 1 FROM claims WHERE customer_id=? AND rule_id=? AND quote_id=? "
                                 "AND status IN ('HELD','COMMITTED')",
                                 (customer_id, rule_id, quote_id)).fetchone()
                return mine is not None

    def release_quote(self, quote_id: str) -> int:
        with self.tx() as c:
            return c.execute("UPDATE claims SET status='RELEASED' WHERE quote_id=? AND status='HELD'",
                             (quote_id,)).rowcount

    def commit_quote(self, quote_id: str) -> int:
        now = time.time()
        with self.tx() as c:
            return c.execute("UPDATE claims SET status='COMMITTED', committed_at=? "
                             "WHERE quote_id=? AND status='HELD' AND held_until>?",
                             (now, quote_id, now)).rowcount

    def claim_states(self, quote_id: str):
        with self.read() as c:
            return [dict(r) for r in c.execute(
                "SELECT rule_id, status FROM claims WHERE quote_id=?", (quote_id,))]
