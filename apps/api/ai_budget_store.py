"""Durable, local-only fictional credit reservations. No provider billing."""
from contextlib import closing, contextmanager
import os
from pathlib import Path
import sqlite3
from uuid import uuid4

from apps.api.ai_budget import MODEL_POLICY, MAX_BUDGET, counters, max_cost, usage_cost


class BudgetStorageError(RuntimeError):
    """A budget cannot be safely read or updated."""


class SQLiteBudget:
    """One SQLite ledger in a private, trusted local directory.

    Pending reservations survive restart and are never automatically released.
    No provider reconciliation, rollback detection, distributed storage or reset.
    Each operation has its own connection and a serialized write transaction.
    """
    def __init__(self, path, limit, *, create=False):
        if type(limit) is not int or not 0 <= limit <= MAX_BUDGET:
            raise ValueError("invalid fictional credit limit")
        self.path = Path(path).absolute()
        self.limit = limit
        self.identity = None
        if create:
            # Never overwrite or silently replace a ledger.
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.close(fd)
                with closing(self._connect()) as db, db:
                    db.execute("PRAGMA synchronous=FULL")
                    db.execute("BEGIN IMMEDIATE")
                    db.execute("CREATE TABLE meta (version INTEGER, identity TEXT, cap INTEGER)")
                    db.execute("INSERT INTO meta VALUES (1, ?, ?)", (uuid4().hex, limit))
                    db.execute("CREATE TABLE denied (model TEXT PRIMARY KEY, count INTEGER NOT NULL)")
                    db.executemany("INSERT INTO denied VALUES (?, 0)", [(m,) for m in MODEL_POLICY])
                    db.execute("""CREATE TABLE tickets (
                        id TEXT PRIMARY KEY, model TEXT NOT NULL, state TEXT NOT NULL,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        duration INTEGER NOT NULL DEFAULT 0,
                        tokens_in INTEGER NOT NULL DEFAULT 0,
                        tokens_out INTEGER NOT NULL DEFAULT 0)""")
            except (OSError, sqlite3.Error):
                raise BudgetStorageError("ledger_create_failed") from None
        with self._transaction() as db:
            self.identity = self._metadata(db)
            self._summary(db)

    def _connect(self):
        if self.path.is_symlink() or not self.path.is_file():
            raise BudgetStorageError("ledger_unavailable")
        return sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=2)

    @contextmanager
    def _transaction(self):
        try:
            with closing(self._connect()) as db:
                db.execute("PRAGMA synchronous=FULL")
                db.execute("BEGIN IMMEDIATE")
                yield db
                db.commit()
        except (sqlite3.Error, OSError):
            raise BudgetStorageError("ledger_transaction_failed") from None

    def _metadata(self, db):
        rows = db.execute("SELECT version, identity, cap FROM meta").fetchall()
        if (len(rows) != 1 or rows[0][0] != 1 or rows[0][2] != self.limit or
                not isinstance(rows[0][1], str) or len(rows[0][1]) != 32 or
                (self.identity is not None and rows[0][1] != self.identity)):
            raise BudgetStorageError("ledger_identity_or_limit_mismatch")
        return rows[0][1]

    def _summary(self, db):
        self._metadata(db)
        models = {m: counters() for m in MODEL_POLICY}
        denied = db.execute("SELECT model, count FROM denied").fetchall()
        if {m for m, _ in denied} != set(models) or len(denied) != len(models):
            raise BudgetStorageError("ledger_invalid_denials")
        for m, n in denied:
            if type(n) is not int or n < 0:
                raise BudgetStorageError("ledger_invalid_denials")
            models[m]["budget_denied"] = n
        reserved = spent = uncertain = 0
        for m, state, attempts, duration, n_in, n_out in db.execute(
                "SELECT model,state,attempts,duration,tokens_in,tokens_out FROM tickets"):
            if (m not in models or state not in {"pending", "confirmed", "rejected", "unknown"} or
                    any(type(x) is not int or x < 0 for x in (attempts, duration, n_in, n_out)) or
                    (state == "pending" and any((attempts, duration, n_in, n_out))) or
                    (state != "confirmed" and (n_in or n_out))):
                raise BudgetStorageError("ledger_invalid_ticket")
            row = models[m]
            row["admitted"] += 1
            row["attempts"] += attempts
            row["duration_ms_total"] += duration
            row["duration_ms_max"] = max(row["duration_ms_max"], duration)
            if state == "pending":
                reserved += max_cost(m)
            elif state == "confirmed":
                cost = usage_cost(m, {"input_tokens": n_in, "output_tokens": n_out})
                if cost is None:
                    raise BudgetStorageError("ledger_invalid_usage")
                spent += cost
                row["spent_credits"] += cost
                row["success"] += 1
                row["input_tokens"] += n_in
                row["output_tokens"] += n_out
            elif state == "rejected":
                row["upstream_rejected"] += 1
            else:
                uncertain += max_cost(m)
                row["uncertain_credits"] += max_cost(m)
                row["unknown"] += 1
        available = self.limit - reserved - spent - uncertain
        if available < 0:
            raise BudgetStorageError("ledger_over_limit")
        return {"synthetic": True, "scope": "local_sqlite_ledger", "unit": "fictional_credits",
                "limit_credits": self.limit, "spent_credits": spent, "reserved_credits": reserved,
                "uncertain_credits": uncertain, "available_credits": available, "models": models}

    def snapshot(self):
        with self._transaction() as db:
            return self._summary(db)

    def reserve(self, model):
        amount = max_cost(model)
        with self._transaction() as db:
            if self._summary(db)["available_credits"] < amount:
                db.execute("UPDATE denied SET count=count+1 WHERE model=?", (model,))
                return None
            ticket = uuid4().hex
            db.execute("INSERT INTO tickets (id,model,state) VALUES (?,?,'pending')", (ticket, model))
            return ticket

    def finish(self, ticket, status, result):
        with self._transaction() as db:
            self._summary(db)
            old = db.execute("SELECT model,state FROM tickets WHERE id=?", (ticket,)).fetchone()
            if old is None or old[1] != "pending":
                raise KeyError("unknown or already settled ticket")
            model = old[0]
            attempts, duration = result["attempts"], result["duration_ms"]
            if any(type(x) is not int or x < 0 for x in (attempts, duration)):
                raise BudgetStorageError("invalid_settlement")
            cost = usage_cost(model, result["usage"]) if status == 200 else None
            n_in = n_out = 0
            if cost is not None:
                state, label = "confirmed", "confirmed"
                n_in, n_out = result["usage"]["input_tokens"], result["usage"]["output_tokens"]
            elif (status, result["status"]) in ((429, "rate_limited"), (503, "unavailable")):
                state, label, cost = "rejected", "fixture_rejected", 0
            else:
                state, label = "unknown", "uncertain"
            db.execute("""UPDATE tickets SET state=?,attempts=?,duration=?,tokens_in=?,tokens_out=?
                          WHERE id=?""", (state, attempts, duration, n_in, n_out, ticket))
            self._summary(db)
            return {"charge_state": label, "simulated_cost_credits": cost}
