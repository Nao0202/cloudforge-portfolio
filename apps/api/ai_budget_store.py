"""Durable, local-only fictional credit reservations. No provider billing."""
from contextlib import closing, contextmanager
import os
from pathlib import Path
import re
import sqlite3
import stat
from uuid import uuid4

from apps.api.ai_budget import MODEL_POLICY, MAX_BUDGET, counters, max_cost, usage_cost


_SCOPE_ID = re.compile(r"[a-z][a-z0-9-]{0,31}", re.ASCII)
_HEX_ID = re.compile(r"[0-9a-f]{32}", re.ASCII)


class BudgetStorageError(RuntimeError):
    """A budget cannot be safely read or updated."""


class SQLiteBudget:
    """One SQLite ledger in a private, trusted local directory.

    Pending reservations survive restart and are never automatically released.
    No provider reconciliation, rollback detection, distributed storage or reset.
    Each operation has its own connection and a serialized write transaction.
    """
    def __init__(self, path, limit, *, create=False, ownership=None, expected_identity=None):
        if type(limit) is not int or not 0 <= limit <= MAX_BUDGET:
            raise ValueError("invalid fictional credit limit")
        if ownership is not None:
            if (type(ownership) is not tuple or len(ownership) != 3 or
                    any(type(value) is not str or _SCOPE_ID.fullmatch(value) is None
                        for value in ownership[:2]) or
                    type(ownership[2]) is not str or _HEX_ID.fullmatch(ownership[2]) is None):
                raise ValueError("invalid ledger ownership")
            if not create and expected_identity is None:
                raise ValueError("scoped ledger reopen requires expected identity")
        if expected_identity is not None and (create or ownership is None or
                type(expected_identity) is not str or _HEX_ID.fullmatch(expected_identity) is None):
            raise ValueError("invalid expected ledger identity")
        self.path = Path(path).absolute()
        self.limit = limit
        self._ownership = ownership
        self.identity = expected_identity
        self._file_identity = None
        self._creating = create
        if ownership is not None:
            if ".." in self.path.parts:
                raise ValueError("scoped ledger path cannot traverse parents")
            self._check_private_parent()
        if create:
            # Never overwrite or silently replace a ledger.
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.close(fd)
                if ownership is not None:
                    self._check_scoped_file(allow_empty=True)
                with closing(self._connect()) as db, db:
                    if ownership is not None and db.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
                        raise BudgetStorageError("ledger_journal_mode_mismatch")
                    db.execute("PRAGMA synchronous=FULL")
                    db.execute("BEGIN IMMEDIATE")
                    if ownership is not None:
                        self._check_scoped_file(allow_empty=True, reject_sidecars=False)
                        db.execute("PRAGMA user_version=2")
                    db.execute("CREATE TABLE meta (version INTEGER, identity TEXT, cap INTEGER)")
                    version = 1 if ownership is None else 2
                    db.execute("INSERT INTO meta VALUES (?, ?, ?)", (version, uuid4().hex, limit))
                    if ownership is not None:
                        db.execute("""CREATE TABLE ownership (
                            id INTEGER PRIMARY KEY CHECK(id=1), project_id TEXT NOT NULL,
                            environment_id TEXT NOT NULL, registry_id TEXT NOT NULL)""")
                        db.execute("INSERT INTO ownership VALUES (1, ?, ?, ?)", ownership)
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
        self._creating = False
        with self._transaction(read_only=ownership is not None) as db:
            self.identity = self._metadata(db)
            self._summary(db)

    def _check_private_parent(self):
        try:
            for index, parent in enumerate(self.path.parents):
                info = parent.lstat()
                if not stat.S_ISDIR(info.st_mode):
                    raise BudgetStorageError("ledger_parent_unavailable")
                if index == 0 and (info.st_uid != os.getuid() or info.st_mode & 0o077):
                    raise BudgetStorageError("ledger_parent_not_private")
        except OSError:
            raise BudgetStorageError("ledger_parent_unavailable") from None

    def _check_scoped_file(self, *, allow_empty=False, reject_sidecars=True):
        self._check_private_parent()
        try:
            if reject_sidecars:
                for suffix in ("-wal", "-shm", "-journal"):
                    try:
                        Path(str(self.path) + suffix).lstat()
                    except FileNotFoundError:
                        continue
                    raise BudgetStorageError("ledger_sidecar_present")
            info = self.path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or
                    info.st_mode & 0o077 or info.st_nlink != 1):
                raise BudgetStorageError("ledger_not_private_regular_file")
            identity = (info.st_dev, info.st_ino)
            if self._file_identity is not None and self._file_identity != identity:
                raise BudgetStorageError("ledger_file_identity_mismatch")
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as source:
                opened = os.fstat(source.fileno())
                if ((opened.st_dev, opened.st_ino) != identity or
                        not stat.S_ISREG(opened.st_mode) or opened.st_uid != os.getuid() or
                        opened.st_mode & 0o077 or opened.st_nlink != 1):
                    raise BudgetStorageError("ledger_file_identity_mismatch")
                header = source.read(100)
            if not (allow_empty and not header and info.st_size == 0):
                if (len(header) != 100 or header[:16] != b"SQLite format 3\x00" or
                        header[18:20] != b"\x01\x01"):
                    raise BudgetStorageError("ledger_invalid_or_wal_header")
            self._file_identity = identity
        except OSError:
            raise BudgetStorageError("ledger_unavailable") from None

    def _connect(self, *, read_only=False):
        if self._ownership is not None:
            self._check_scoped_file(allow_empty=self._creating)
        elif self.path.is_symlink() or not self.path.is_file():
            raise BudgetStorageError("ledger_unavailable")
        mode = "ro" if read_only else "rw"
        return sqlite3.connect(self.path.as_uri() + f"?mode={mode}", uri=True, timeout=2)

    @contextmanager
    def _transaction(self, *, read_only=False):
        try:
            with closing(self._connect(read_only=read_only)) as db:
                if read_only:
                    db.execute("PRAGMA query_only=ON")
                    db.execute("BEGIN")
                else:
                    db.execute("PRAGMA synchronous=FULL")
                    db.execute("BEGIN IMMEDIATE")
                if self._ownership is not None:
                    self._check_scoped_file(reject_sidecars=read_only)
                    if db.execute("PRAGMA journal_mode").fetchone() != ("delete",):
                        raise BudgetStorageError("ledger_journal_mode_mismatch")
                yield db
                if self._ownership is not None:
                    self._check_scoped_file(reject_sidecars=read_only)
                if not read_only:
                    db.commit()
            if self._ownership is not None:
                self._check_scoped_file()
        except (sqlite3.Error, OSError):
            raise BudgetStorageError("ledger_transaction_failed") from None

    def _metadata(self, db):
        rows = db.execute("SELECT version, identity, cap FROM meta").fetchall()
        version = 1 if self._ownership is None else 2
        if db.execute("PRAGMA user_version").fetchone() != ((0 if version == 1 else 2),):
            raise BudgetStorageError("ledger_schema_version_mismatch")
        if (len(rows) != 1 or type(rows[0][0]) is not int or rows[0][0] != version or
                type(rows[0][2]) is not int or rows[0][2] != self.limit or
                not isinstance(rows[0][1], str) or len(rows[0][1]) != 32 or
                (version == 2 and _HEX_ID.fullmatch(rows[0][1]) is None) or
                (self.identity is not None and rows[0][1] != self.identity)):
            raise BudgetStorageError("ledger_identity_or_limit_mismatch")
        ownership_schema = db.execute("SELECT name,type FROM sqlite_master WHERE name = 'ownership' COLLATE NOCASE").fetchall()
        if version == 1:
            if ownership_schema:
                raise BudgetStorageError("ledger_ownership_mismatch")
        else:
            objects = db.execute(
                "SELECT name,type FROM sqlite_master WHERE name NOT GLOB 'sqlite_*'").fetchall()
            expected = {(name, "table") for name in ("meta", "ownership", "denied", "tickets")}
            if (ownership_schema != [("ownership", "table")] or set(objects) != expected or
                    len(objects) != len(expected) or db.execute("PRAGMA table_xinfo(ownership)").fetchall() != [
                        (0, "id", "INTEGER", 0, None, 1, 0),
                        (1, "project_id", "TEXT", 1, None, 0, 0),
                        (2, "environment_id", "TEXT", 1, None, 0, 0),
                        (3, "registry_id", "TEXT", 1, None, 0, 0)]):
                raise BudgetStorageError("ledger_ownership_mismatch")
            owned = db.execute("SELECT id,project_id,environment_id,registry_id FROM ownership").fetchall()
            if (len(owned) != 1 or type(owned[0][0]) is not int or
                    any(type(value) is not str for value in owned[0][1:]) or
                    owned[0] != (1, *self._ownership)):
                raise BudgetStorageError("ledger_ownership_mismatch")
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
        summary = {"synthetic": True, "scope": "local_sqlite_ledger", "unit": "fictional_credits",
                "limit_credits": self.limit, "spent_credits": spent, "reserved_credits": reserved,
                "uncertain_credits": uncertain, "available_credits": available, "models": models}
        if self._ownership is not None:
            project, environment, registry = self._ownership
            summary["ownership"] = {"project_id": project, "environment_id": environment,
                                    "registry_id": registry}
        return summary

    def snapshot(self):
        with self._transaction(read_only=self._ownership is not None) as db:
            return self._summary(db)

    def snapshot_readonly(self):
        with self._transaction(read_only=True) as db:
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
