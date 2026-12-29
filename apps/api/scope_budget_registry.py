"""Bind fictional-credit ledgers to validated synthetic monitor scopes (local owner only)."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from uuid import uuid4

from .ai_budget import MAX_BUDGET
from .ai_budget_store import SQLiteBudget, BudgetStorageError
from .observation_history import read_full_snapshot
from .project_manifest import ID, MAX_BYTES

HEX_ID = re.compile(r"[0-9a-f]{32}", re.ASCII)
HEX_SHA = re.compile(r"[0-9a-f]{64}", re.ASCII)
REGISTRY = "registry.json"
CREDITS = ("limit_credits", "spent_credits", "reserved_credits", "uncertain_credits", "available_credits")


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate registry key")
        result[key] = value
    return result


def _is_text(value, pattern):
    return type(value) is str and pattern.fullmatch(value) is not None


def _scope(project, environment):
    if not _is_text(project, ID) or not _is_text(environment, ID):
        raise ValueError("invalid scope")
    return project, environment


def _integer(value, minimum=0, maximum=None):
    return type(value) is int and value >= minimum and (maximum is None or value <= maximum)


def _identity(info):
    return info.st_dev, info.st_ino


def _directory(path, *, private=False):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("unsafe directory")
    if private and (info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise ValueError("directory not private")
    return _identity(info)


def _path(value):
    path = Path(value).absolute()
    if ".." in path.parts:
        raise ValueError("parent traversal refused")
    for parent in path.parents:
        _directory(parent)
    return path


def _paths(monitor, root):
    monitor, root = _path(monitor), _path(root)
    if monitor == root or root in monitor.parents or monitor in root.parents:
        raise ValueError("monitor and registry must not overlap")
    return monitor, root


def _private_file(info, *, private=True):
    return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and
            (not private or (info.st_uid == os.getuid() and not info.st_mode & 0o077)))


def _read_file(path, *, size, bounded, private=True):
    _path(path)
    before = path.lstat()
    if not _private_file(before, private=private) or (bounded and not 1 <= before.st_size <= size):
        raise ValueError("unsafe file")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        opened = os.fstat(source.fileno())
        if not _private_file(opened, private=private) or _identity(before) != _identity(opened):
            raise ValueError("file replaced")
        content = source.read(size + 1 if bounded else size)
        after_fd = os.fstat(source.fileno())
    after = path.lstat()
    if (not _private_file(after, private=private) or not _private_file(after_fd, private=private) or
            _identity(before) != _identity(after) or _identity(before) != _identity(after_fd)):
        raise ValueError("file replaced")
    if bounded and (not 1 <= len(content) <= size or len(content) != before.st_size or
                    after.st_size != before.st_size or after_fd.st_size != before.st_size or
                    after.st_mtime_ns != before.st_mtime_ns or after_fd.st_mtime_ns != before.st_mtime_ns):
        raise ValueError("file changed while reading")
    return content, _identity(before)


def _no_sidecars(path):
    for suffix in ("-wal", "-shm", "-journal"):
        try:
            Path(str(path) + suffix).lstat()
        except FileNotFoundError:
            continue
        raise ValueError("database sidecar present")


def _sqlite_identity(path, *, private):
    _no_sidecars(path)
    header, identity = _read_file(path, size=100, bounded=False, private=private)
    if len(header) != 100 or header[:16] != b"SQLite format 3\x00" or header[18:20] != b"\x01\x01":
        raise ValueError("invalid database or WAL mode")
    _no_sidecars(path)
    return identity


def _monitor(monitor):
    identity = _sqlite_identity(monitor, private=False)
    registry = read_full_snapshot(monitor)[-1]
    if registry is None or registry.get("version") not in (2, 3):
        raise ValueError("scoped monitor registry required")
    version = registry["version"]
    scopes = sorted(registry["scopes"], key=lambda row: row["target"])
    fingerprint = {"version": version, "scopes": scopes,
                   "manifest_sha256": registry["manifest_sha256"] if version == 3 else None}
    digest = hashlib.sha256(_canonical(fingerprint)).hexdigest()
    if _sqlite_identity(monitor, private=False) != identity:
        raise ValueError("monitor replaced")
    return {"version": version, "scope_sha256": digest, "dev": identity[0], "ino": identity[1]}, {
        _scope(row["project_id"], row["environment_id"]) for row in scopes}


def _directory_name(project, environment):
    return ".".join(_scope(project, environment))


def _validate_registry(value):
    if (type(value) is not dict or set(value) != {"version", "registry_id", "monitor", "bindings"} or
            type(value["version"]) is not int or value["version"] != 1 or
            not _is_text(value["registry_id"], HEX_ID)):
        raise ValueError("invalid registry identity")
    monitor = value["monitor"]
    if (type(monitor) is not dict or set(monitor) != {"version", "scope_sha256", "dev", "ino"} or
            type(monitor["version"]) is not int or monitor["version"] not in (2, 3) or
            not _is_text(monitor["scope_sha256"], HEX_SHA) or not _integer(monitor["dev"]) or
            not _integer(monitor["ino"], 1)):
        raise ValueError("invalid monitor binding")
    rows = value["bindings"]
    if type(rows) is not list or not 1 <= len(rows) <= 8:
        raise ValueError("invalid bindings count")
    seen_scopes = set()
    seen_identity = {value["registry_id"]}
    seen_inode = {(monitor["dev"], monitor["ino"])}
    for row in rows:
        if (type(row) is not dict or set(row) != {"project_id", "environment_id", "cap", "identity", "dev", "ino"} or
                not _integer(row["cap"], 0, MAX_BUDGET) or not _is_text(row["identity"], HEX_ID) or
                not _integer(row["dev"]) or not _integer(row["ino"], 1)):
            raise ValueError("invalid ledger binding")
        scope = _scope(row["project_id"], row["environment_id"])
        inode = (row["dev"], row["ino"])
        if scope in seen_scopes or row["identity"] in seen_identity or inode in seen_inode:
            raise ValueError("duplicate ledger binding")
        seen_scopes.add(scope)
        seen_identity.add(row["identity"])
        seen_inode.add(inode)
    if rows != sorted(rows, key=lambda row: (row["project_id"], row["environment_id"])):
        raise ValueError("noncanonical registry order")
    return value


def _load(root):
    raw, identity = _read_file(root / REGISTRY, size=MAX_BYTES, bounded=True)
    value = _validate_registry(json.loads(raw.decode("ascii"), object_pairs_hook=_unique))
    if raw != _canonical(value):
        raise ValueError("noncanonical registry encoding")
    return value, raw, identity


def _entries(path):
    return {item.name for item in path.iterdir()}


def _sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _publish(root, value):
    raw = _canonical(_validate_registry(value))
    if len(raw) > MAX_BYTES:
        raise ValueError("registry too large")
    temporary = root / ".registry.tmp"
    fd = os.open(temporary, os.O_WRONLY | os.O_EXCL | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as target:
        target.write(raw)
        target.flush()
        os.fsync(target.fileno())
    os.link(temporary, root / REGISTRY, follow_symlinks=False)
    temporary.unlink()
    _sync_dir(root)


def _binding_snapshot(root, row, registry_id):
    scope = _scope(row["project_id"], row["environment_id"])
    directory = root / _directory_name(*scope)
    directory_identity = _directory(directory, private=True)
    if _entries(directory) != {"budget.sqlite"}:
        raise ValueError("unexpected ledger directory entries")
    path = directory / "budget.sqlite"
    expected = (row["dev"], row["ino"])
    if _sqlite_identity(path, private=True) != expected:
        raise ValueError("ledger replaced")
    budget = SQLiteBudget(path, row["cap"], ownership=(*scope, registry_id),
                          expected_identity=row["identity"])
    summary = budget.snapshot_readonly()
    if (_sqlite_identity(path, private=True) != expected or
            _directory(directory, private=True) != directory_identity or
            _entries(directory) != {"budget.sqlite"}):
        raise ValueError("ledger replaced")
    return {key: summary[key] for key in CREDITS}


def _check_bindings(root, value, known, *, published):
    expected_entries = {REGISTRY} if published else set()
    expected_entries.update(_directory_name(row["project_id"], row["environment_id"]) for row in value["bindings"])
    if _entries(root) != expected_entries:
        raise ValueError("unexpected registry entries")
    snapshots = {}
    for row in value["bindings"]:
        scope = _scope(row["project_id"], row["environment_id"])
        if scope not in known:
            raise ValueError("unknown assigned scope")
        snapshots[scope] = _binding_snapshot(root, row, value["registry_id"])
    if _entries(root) != expected_entries:
        raise ValueError("registry changed")
    for row in value["bindings"]:
        directory = root / _directory_name(row["project_id"], row["environment_id"])
        _directory(directory, private=True)
        if (_entries(directory) != {"budget.sqlite"} or
                _sqlite_identity(directory / "budget.sqlite", private=True) != (row["dev"], row["ino"])):
            raise ValueError("ledger changed")
    return snapshots


def initialize_registry(monitor, root, allocations):
    monitor, root = _paths(monitor, root)
    monitor_binding, known = _monitor(monitor)
    if type(allocations) not in (list, tuple) or not 1 <= len(allocations) <= 8:
        raise ValueError("invalid allocation count")
    planned = {}
    for allocation in allocations:
        if type(allocation) is not tuple or len(allocation) != 3:
            raise ValueError("invalid allocation")
        project, environment, cap = allocation
        scope = _scope(project, environment)
        if scope not in known or scope in planned or not _integer(cap, 0, MAX_BUDGET):
            raise ValueError("invalid allocation")
        planned[scope] = cap
    # All declared allocations and monitor evidence are validated before root creation.
    root.mkdir(mode=0o700, exist_ok=False)
    root_identity = _directory(root, private=True)
    _sync_dir(root.parent)
    registry_id = uuid4().hex
    value = {"version": 1, "registry_id": registry_id, "monitor": monitor_binding, "bindings": []}
    for scope, cap in sorted(planned.items()):
        directory = root / _directory_name(*scope)
        directory.mkdir(mode=0o700, exist_ok=False)
        _directory(directory, private=True)
        path = directory / "budget.sqlite"
        budget = SQLiteBudget(path, cap, create=True, ownership=(*scope, registry_id))
        dev, ino = _sqlite_identity(path, private=True)
        value["bindings"].append({"project_id": scope[0], "environment_id": scope[1], "cap": cap,
                                  "identity": budget.identity, "dev": dev, "ino": ino})
        _sync_dir(directory)
    _validate_registry(value)
    _check_bindings(root, value, known, published=False)
    if _monitor(monitor) != (monitor_binding, known) or _directory(root, private=True) != root_identity:
        raise ValueError("registry or monitor changed")
    _publish(root, value)
    loaded, _, _ = _load(root)
    if loaded != value or _directory(root, private=True) != root_identity:
        raise ValueError("registry changed")
    return len(planned)


def _status(scope=None, state="unknown", budget=None):
    return {"synthetic": True, "scope": ({"project_id": scope[0], "environment_id": scope[1]} if scope else None),
            "state": state, "unit": "fictional_credits", "budget": budget}


def scoped_budget_status(monitor, root, project, environment):
    scope = None
    try:
        requested = _scope(project, environment)
        monitor, root = _paths(monitor, root)
        monitor_binding, known = _monitor(monitor)
        if requested not in known:
            return _status()
        scope = requested
        root_identity = _directory(root, private=True)
        value, raw, identity = _load(root)
        if value["monitor"] != monitor_binding:
            raise ValueError("monitor binding mismatch")
        snapshots = _check_bindings(root, value, known, published=True)
        if (_monitor(monitor) != (monitor_binding, known) or _load(root) != (value, raw, identity) or
                _directory(root, private=True) != root_identity):
            raise ValueError("registry or monitor changed")
        if scope not in snapshots:
            return _status(scope, "unassigned")
        return _status(scope, "assigned", snapshots[scope])
    except (OSError, sqlite3.Error, BudgetStorageError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        return _status(scope)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "CloudForge: invalid arguments\n")


def _allocation(value):
    parts = value.split(":")
    if len(parts) != 3 or re.fullmatch(r"(?:0|[1-9][0-9]{0,6})", parts[2], re.ASCII) is None:
        raise argparse.ArgumentTypeError("invalid allocation")
    try:
        project, environment = _scope(*parts[:2])
        cap = int(parts[2])
        if not _integer(cap, 0, MAX_BUDGET):
            raise ValueError("invalid cap")
    except ValueError:
        raise argparse.ArgumentTypeError("invalid allocation") from None
    return project, environment, cap


def main():
    parser = _Parser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    init = commands.add_parser("init")
    init.add_argument("monitor_db", type=Path)
    init.add_argument("new_root", type=Path)
    init.add_argument("--allocation", action="append", type=_allocation, required=True)
    status = commands.add_parser("status")
    status.add_argument("monitor_db", type=Path)
    status.add_argument("root", type=Path)
    status.add_argument("--project", required=True)
    status.add_argument("--environment", required=True)
    args = parser.parse_args()
    if args.command == "init":
        if len(args.allocation) > 8:
            parser.error("too many allocations")
        try:
            count = initialize_registry(args.monitor_db, args.new_root, args.allocation)
            print(json.dumps({"synthetic": True, "state": "initialized", "assigned_scopes": count}))
            return 0
        except (OSError, sqlite3.Error, BudgetStorageError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
            print(json.dumps({"synthetic": True, "state": "unknown"}))
            return 1
    payload = scoped_budget_status(args.monitor_db, args.root, args.project, args.environment)
    print(json.dumps(payload))
    return 1 if payload["state"] == "unknown" else 0


if __name__ == "__main__":
    raise SystemExit(main())
