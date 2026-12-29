"""Read-only recovery evidence for a quiesced, trusted synthetic owner.

A pin identifies exact bytes, not their freshness or origin. No result is
permission to restore, rebind, or run any ledger.
"""
import argparse
import hashlib
import hmac
import json
import os
import sys

from . import scope_budget_registry as r
from . import scoped_ai_rehearsal as m
from .ai_budget import MAX_BUDGET
from .ai_rehearsal import SELECTION_NAME


MAX_FILE = 64 * 1024 * 1024
MAX_EVIDENCE = 64 * 1024


def need(condition):
    if not condition:
        raise ValueError("recovery evidence blocked")


def keys(obj, names):
    need(type(obj) is dict and set(obj) == set(names.split()))


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def canonical(value):
    return r._canonical(value) + b"\n"


def inode(value):
    keys(value, "dev ino")
    need(r._integer(value["dev"]) and r._integer(value["ino"], 1))
    return value


def digest(value):
    need(r._is_text(value, r.HEX_SHA))
    return value


def file_record(value):
    keys(value, "sha256 size dev ino")
    digest(value["sha256"])
    inode({k: value[k] for k in ("dev", "ino")})
    need(r._integer(value["size"], 1, MAX_FILE))
    return value


def identity(value):
    return {k: value[k] for k in ("dev", "ino")}


def credits(value, cap):
    keys(value, " ".join(r.CREDITS))
    need(all(r._integer(v, 0, MAX_BUDGET) for v in value.values()))
    need(value["limit_credits"] == cap and
         sum(value[k] for k in r.CREDITS[1:]) == cap)
    return value


def validate(value, scope):
    keys(value, "version synthetic scope binding selection files")
    need(type(value["version"]) is int and value["version"] == 1 and
         value["synthetic"] is True)
    wanted = {"project_id": scope[0], "environment_id": scope[1]}
    need(value["scope"] == wanted)
    binding = value["binding"]
    keys(binding, "scope registry monitor ledger")
    need(binding["scope"] == wanted)
    reg = binding["registry"]
    keys(reg, "identity root file sha256")
    need(r._is_text(reg["identity"], r.HEX_ID))
    inode(reg["root"])
    inode(reg["file"])
    digest(reg["sha256"])
    selection = value["selection"]
    keys(selection, "active_sha256 previous_sha256 dir")
    digest(selection["active_sha256"])
    if selection["previous_sha256"] is not None:
        digest(selection["previous_sha256"])
        need(selection["previous_sha256"] != selection["active_sha256"])
    inode(selection["dir"])
    files = value["files"]
    keys(files, "monitor registry selection ledgers")
    for name in ("monitor", "registry", "selection"):
        file_record(files[name])
    need(identity(files["registry"]) == reg["file"] and
         files["registry"]["sha256"] == reg["sha256"] and
         identity(files["monitor"]) == identity(binding["monitor"]))
    rows = files["ledgers"]
    need(type(rows) is list and 1 <= len(rows) <= 8)
    template = ("project_id", "environment_id", "cap", "identity", "dev", "ino")
    bindings = []
    selected = None
    for row in rows:
        keys(row, "project_id environment_id cap identity sha256 size dev ino budget")
        row_scope = r._scope(row["project_id"], row["environment_id"])
        need(r._integer(row["cap"], 0, MAX_BUDGET))
        file_record({k: row[k] for k in ("sha256", "size", "dev", "ino")})
        credits(row["budget"], row["cap"])
        bindings.append({k: row[k] for k in template})
        if row_scope == scope:
            selected = row
    r._validate_registry({"version": 1, "registry_id": reg["identity"],
                          "monitor": binding["monitor"], "bindings": bindings})
    need(selected is not None)
    ledger = binding["ledger"]
    keys(ledger, "identity cap dev ino")
    need(r._is_text(ledger["identity"], r.HEX_ID))
    need(r._integer(ledger["cap"], 0, MAX_BUDGET))
    inode(identity(ledger))
    need(ledger == {k: selected[k] for k in
                    ("identity", "cap", "dev", "ino")})
    ids = [(v["dev"], v["ino"]) for v in
           [files["monitor"], files["registry"], files["selection"], *rows,
            reg["root"], selection["dir"]]]
    need(len(ids) == len(set(ids)))
    return selected["budget"]


def read_record(path, *, sqlite=False):
    if sqlite:
        r._sqlite_identity(path, private=True)
    before = path.lstat()
    raw, ident = r._read_file(path, size=MAX_FILE, bounded=True)
    after = path.lstat()
    need(r._identity(before) == ident == r._identity(after) and
         before.st_size == after.st_size == len(raw) and
         before.st_mtime_ns == after.st_mtime_ns)
    if sqlite:
        need(r._sqlite_identity(path, private=True) == ident)
    return {"sha256": sha(raw), "size": len(raw), **m._pair(ident)}, after.st_mtime_ns


def dir_record(path, expected):
    ident = r._directory(path, private=True)
    need(r._entries(path) == expected)
    return ident, path.lstat().st_mtime_ns


def bounded_live_files(monitor, root):
    # Reject oversized DBs before any logical SQLite read.
    r._directory(root, private=True)
    registry, _, _ = r._load(root)
    paths = [monitor]
    for row in registry["bindings"]:
        directory = root / r._directory_name(row["project_id"], row["environment_id"])
        r._directory(directory, private=True)
        need(r._entries(directory) == {"budget.sqlite"})
        paths.append(directory / "budget.sqlite")
    for path in paths:
        info = path.lstat()
        need(r._private_file(info) and 1 <= info.st_size <= MAX_FILE)
        need(r._sqlite_identity(path, private=True) == r._identity(info))


def collect(monitor, root, state, scope):
    bounded_live_files(monitor, root)
    binding, selected = m._snapshot(monitor, root, scope)
    selection, active, _, selection_id = m._selection(state, binding)
    registry, raw, registry_id = r._load(root)
    monitor_info, known = r._monitor(monitor)
    need(monitor_info == binding["monitor"] == registry["monitor"])
    need(registry["registry_id"] == binding["registry"]["identity"])
    need(sha(raw) == binding["registry"]["sha256"])
    budgets = r._check_bindings(root, registry, known, published=True)
    need(budgets[scope] == selected)
    names = {r._directory_name(row["project_id"], row["environment_id"])
             for row in registry["bindings"]}
    dirs = [(root, {r.REGISTRY} | names), (state, {SELECTION_NAME})]
    dirs += [(root / name, {"budget.sqlite"}) for name in sorted(names)]
    dir_before = [dir_record(path, entries) for path, entries in dirs]
    records = {}
    stamps = []
    for name, path, is_sqlite in (
            ("monitor", monitor, True), ("registry", root / r.REGISTRY, False),
            ("selection", state / SELECTION_NAME, False)):
        record, stamp = read_record(path, sqlite=is_sqlite)
        records[name] = record
        stamps.append(stamp)
    need(identity(records["selection"]) == m._pair(selection_id))
    need(identity(records["registry"]) == m._pair(registry_id))
    need(dir_before[0][0] == (binding["registry"]["root"]["dev"],
                              binding["registry"]["root"]["ino"]))
    rows = []
    for row in registry["bindings"]:
        key = (row["project_id"], row["environment_id"])
        path = root / r._directory_name(*key) / "budget.sqlite"
        record, stamp = read_record(path, sqlite=True)
        need(identity(record) == identity(row))
        rows.append({**row, **record, "budget": budgets[key]})
        stamps.append(stamp)
    records["ledgers"] = rows
    need(dir_before == [dir_record(path, entries) for path, entries in dirs])
    need(m._snapshot(monitor, root, scope) == (binding, selected))
    final_selection, _, _, final_id = m._selection(state, binding)
    need(final_selection == selection and final_id == selection_id)
    value = {"version": 1, "synthetic": True,
             "scope": binding["scope"], "binding": binding,
             "selection": {"active_sha256": active.digest(),
                           "previous_sha256": (None if selection["previous"] is None
                                               else selection["previous"]["sha256"]),
                           "dir": m._pair(dir_before[1][0])},
             "files": records}
    validate(value, scope)
    return value, stamps, dir_before


def checkpoint(monitor_db, budget_root, state_dir, scope):
    monitor, root, state = m._paths(monitor_db, budget_root, state_dir)
    first = collect(monitor, root, state, scope)
    need(first == collect(monitor, root, state, scope))
    raw = canonical(first[0])
    need(len(raw) <= MAX_EVIDENCE)
    return raw


def pinned(path, expected, scope):
    digest(expected)
    raw, _ = r._read_file(r._path(path), size=MAX_EVIDENCE, bounded=True)
    need(hmac.compare_digest(sha(raw), expected))
    value = json.loads(raw.decode("ascii"), object_pairs_hook=r._unique)
    need(canonical(value) == raw)
    validate(value, scope)
    return value, raw


def backup_snapshot(root, value):
    records = value["files"]
    names = {r._directory_name(row["project_id"], row["environment_id"])
             for row in records["ledgers"]}
    dirs = [(root, {"monitor.sqlite", "budget", "selection"}),
            (root / "budget", {r.REGISTRY} | names),
            (root / "selection", {SELECTION_NAME})]
    dirs += [(root / "budget" / name, {"budget.sqlite"}) for name in sorted(names)]
    before = [dir_record(path, entries) for path, entries in dirs]
    expected = [(root / "monitor.sqlite", records["monitor"], True),
                (root / "budget" / r.REGISTRY, records["registry"], False),
                (root / "selection" / SELECTION_NAME, records["selection"], False)]
    expected += [(root / "budget" / r._directory_name(row["project_id"],
                  row["environment_id"]) / "budget.sqlite", row, True)
                 for row in records["ledgers"]]
    actual = []
    for path, old, is_sqlite in expected:
        record, stamp = read_record(path, sqlite=is_sqlite)
        need(record["sha256"] == old["sha256"] and record["size"] == old["size"])
        actual.append((record, stamp))
    need(before == [dir_record(path, entries) for path, entries in dirs])
    return before, actual


def report(state, budget=None):
    return {"synthetic": True, "unit": "fictional_credits", "state": state,
            "budget": budget, "resume_allowed": False}


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError("invalid arguments")


def main(argv=None):
    try:
        p = Parser()
        sub = p.add_subparsers(dest="action", required=True, parser_class=Parser)
        for action in ("checkpoint", "verify-live", "verify-backup"):
            cmd = sub.add_parser(action)
            cmd.add_argument("--project", required=True)
            cmd.add_argument("--environment", required=True)
            if action == "verify-backup":
                cmd.add_argument("--backup-root", required=True)
            else:
                cmd.add_argument("--monitor-db", required=True)
                cmd.add_argument("--budget-root", required=True)
                cmd.add_argument("--state-dir", required=True)
            if action != "checkpoint":
                cmd.add_argument("--checkpoint", required=True)
                cmd.add_argument("--expected-sha256", required=True)
        args = p.parse_args(argv)
        scope = r._scope(args.project, args.environment)
        if args.action == "checkpoint":
            sys.stdout.buffer.write(checkpoint(args.monitor_db, args.budget_root,
                                               args.state_dir, scope))
            return 0
        value, raw = pinned(args.checkpoint, args.expected_sha256, scope)
        if args.action == "verify-live":
            need(checkpoint(args.monitor_db, args.budget_root,
                            args.state_dir, scope) == raw)
            result = report("checkpoint_matched", validate(value, scope))
        else:
            root = r._path(args.backup_root)
            need(backup_snapshot(root, value) == backup_snapshot(root, value))
            result = report("backup_integrity_matched")
    except Exception:
        print(r._canonical(report("blocked")).decode("ascii"))
        return 1
    print(r._canonical(result).decode("ascii"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
