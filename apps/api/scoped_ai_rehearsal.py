"""Manage synthetic profile revisions against an already assigned local v2 ledger.

This is a single-operator local rehearsal, not authorization, a multi-file
transaction, or a way to run a paid provider.
"""
import argparse
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import tempfile

from .ai_budget_store import BudgetStorageError, SQLiteBudget
from .ai_rehearsal import (
    MAX_CONFIG_BYTES, MAX_SELECTION_BYTES, SELECTION_NAME, Profile,
    RehearsalError, execute, revision, validated_revision,
)
from . import scope_budget_registry as registry


def _fail():
    raise RehearsalError("scoped_rehearsal_failed")


def _pair(identity):
    return dict(zip(("dev", "ino"), identity))


def _separate(left, right):
    if left == right or left in right.parents or right in left.parents:
        _fail()


def _paths(monitor_db, budget_root, state_dir):
    monitor, root = registry._paths(monitor_db, budget_root)
    state = registry._path(state_dir)
    _separate(monitor, state)
    _separate(root, state)
    return monitor, root, state


def _snapshot(monitor, root, scope):
    root_id = registry._directory(root, private=True)
    monitor_info, known = registry._monitor(monitor)
    value, raw, file_id = registry._load(root)
    if monitor_info != value["monitor"]:
        _fail()
    statuses = registry._check_bindings(root, value, known, published=True)
    if (registry._directory(root, private=True) != root_id or
            registry._load(root) != (value, raw, file_id) or
            registry._monitor(monitor) != (monitor_info, known) or scope not in statuses):
        _fail()
    row = next(row for row in value["bindings"]
               if (row["project_id"], row["environment_id"]) == scope)
    return {
        "scope": {"project_id": scope[0], "environment_id": scope[1]},
        "registry": {"identity": value["registry_id"],
                     "root": _pair(root_id), "file": _pair(file_id),
                     "sha256": hashlib.sha256(raw).hexdigest()},
        "monitor": monitor_info,
        "ledger": {key: row[key] for key in ("identity", "cap", "dev", "ino")},
    }, statuses[scope]


def _json(raw):
    return json.loads(raw.decode("utf-8"), object_pairs_hook=registry._unique)


def _profile(path):
    raw, _ = registry._read_file(
        registry._path(path), size=MAX_CONFIG_BYTES, bounded=True, private=False)
    return Profile.from_data(_json(raw))


def _selection(state, binding):
    state_id = registry._directory(state, private=True)
    if registry._entries(state) != {SELECTION_NAME}:
        _fail()
    path = state / SELECTION_NAME
    raw, file_id = registry._read_file(path, size=MAX_SELECTION_BYTES, bounded=True)
    info = path.lstat()
    if (stat.S_IMODE(info.st_mode) != 0o600 or registry._identity(info) != file_id or
            registry._directory(state, private=True) != state_id or
            registry._entries(state) != {SELECTION_NAME}):
        _fail()
    value = _json(raw)
    if (type(value) is not dict or set(value) != {"version", "binding", "active", "previous"}
            or type(value["version"]) is not int or value["version"] != 1
            or raw != registry._canonical(value)
            or registry._canonical(value["binding"]) !=
            registry._canonical({**binding, "selection_directory": _pair(state_id)})):
        _fail()
    active = validated_revision(value["active"])
    previous = None if value["previous"] is None else validated_revision(value["previous"])
    cap = binding["ledger"]["cap"]
    if active.budget != cap or (previous is not None and (
            previous.budget != cap or previous.digest() == active.digest())):
        _fail()
    return value, active, raw, file_id


def _publish(state, value, *, prior=None):
    payload = registry._canonical(value)
    if len(payload) > MAX_SELECTION_BYTES:
        _fail()
    path = state / SELECTION_NAME
    fd, tmp = tempfile.mkstemp(prefix=".selection-", dir=state)
    try:
        with os.fdopen(fd, "wb") as target:
            os.fchmod(target.fileno(), 0o600)
            target.write(payload)
            target.flush()
            os.fsync(target.fileno())
        if (_pair(registry._directory(state, private=True)) !=
                value["binding"]["selection_directory"]):
            _fail()
        if prior is None:
            if registry._entries(state) != {Path(tmp).name}:
                _fail()
            os.link(tmp, path, follow_symlinks=False)
        else:
            if (registry._entries(state) != {Path(tmp).name, SELECTION_NAME} or
                    registry._read_file(path, size=MAX_SELECTION_BYTES, bounded=True) != prior):
                _fail()
            os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)
    registry._sync_dir(state)


def _budget_view(snapshot):
    values = {key: snapshot[key] for key in registry.CREDITS}
    if any(not registry._integer(value) for value in values.values()):
        _fail()
    return values


def _report(action, selection, before):
    previous = selection["previous"]
    return {"synthetic": True, "action": action, "unit": "fictional_credits",
            "profile_sha256": selection["active"]["sha256"],
            "previous_profile_sha256": None if previous is None else previous["sha256"],
            "budget_before": _budget_view(before), "budget_after": _budget_view(before),
            "synthetic_upstream_calls": 0}


def _decisions(result, active):
    rows = result["decisions"]
    if type(rows) is not list or len(rows) != len(active.requests):
        _fail()
    allowed = {
        (200, "ok", "confirmed"), (429, "budget_exceeded", "not_sent"),
        (429, "rate_limited", "fixture_rejected"),
        (503, "unavailable", "fixture_rejected"),
        (504, "upstream_timeout", "uncertain"), (502, "invalid_response", "uncertain"),
        (502, "upstream_unknown", "uncertain"),
    }
    decisions = []
    for row, model in zip(rows, active.requests):
        status, outcome, charge = (row["http_status"], row["outcome"], row["charge_state"])
        attempts = row["attempts"]
        if ((status, outcome, charge) not in allowed or type(status) is not int
                or not registry._integer(attempts) or row["model"] != model):
            _fail()
        decisions.append({"http_status": status, "model": model, "outcome": outcome,
                          "attempts": attempts, "charge_state": charge})
    return decisions


def init(monitor_db, budget_root, state_dir, project, environment, profile):
    scope = registry._scope(project, environment)
    monitor, root, state = _paths(monitor_db, budget_root, state_dir)
    binding, before = _snapshot(monitor, root, scope)
    proposed = _profile(profile)
    if proposed.budget != binding["ledger"]["cap"] or _snapshot(monitor, root, scope)[0] != binding:
        _fail()
    # Only explicit initialization may create a directory or first selection.
    # An interrupted initialization must be examined, not silently reused.
    state.mkdir(mode=0o700, exist_ok=False)
    state.chmod(0o700)
    registry._sync_dir(state.parent)
    value = {"version": 1,
             "binding": {**binding, "selection_directory":
                         _pair(registry._directory(state, private=True))},
             "active": revision(proposed), "previous": None}
    _publish(state, value)
    _selection(state, binding)
    return _report("init", value, before)


def _change(action, monitor_db, budget_root, state_dir, project, environment, profile=None):
    scope = registry._scope(project, environment)
    monitor, root, state = _paths(monitor_db, budget_root, state_dir)
    binding, before = _snapshot(monitor, root, scope)
    value, active, raw, file_id = _selection(state, binding)
    if action == "promote":
        proposed = _profile(profile)
        if proposed.budget != binding["ledger"]["cap"] or proposed.digest() == active.digest():
            _fail()
        updated = {**value, "active": revision(proposed), "previous": value["active"]}
    else:
        if value["previous"] is None:
            _fail()
        updated = {**value, "active": value["previous"], "previous": value["active"]}
    if (_snapshot(monitor, root, scope)[0] != binding or
            _selection(state, binding)[2:] != (raw, file_id)):
        _fail()
    _publish(state, updated, prior=(raw, file_id))
    return _report(action, updated, before)


def promote(monitor_db, budget_root, state_dir, project, environment, profile):
    return _change("promote", monitor_db, budget_root, state_dir, project, environment, profile)


def rollback(monitor_db, budget_root, state_dir, project, environment):
    return _change("rollback", monitor_db, budget_root, state_dir, project, environment)


def run_managed(monitor_db, budget_root, state_dir, project, environment):
    scope = registry._scope(project, environment)
    monitor, root, state = _paths(monitor_db, budget_root, state_dir)
    binding, before = _snapshot(monitor, root, scope)
    value, active, raw, file_id = _selection(state, binding)
    ledger = root / registry._directory_name(*scope) / "budget.sqlite"
    expected = binding["ledger"]
    expected_file = (expected["dev"], expected["ino"])
    if registry._sqlite_identity(ledger, private=True) != expected_file:
        _fail()
    budget = SQLiteBudget(ledger, expected["cap"], create=False,
                          ownership=(*scope, binding["registry"]["identity"]),
                          expected_identity=expected["identity"])
    if (_snapshot(monitor, root, scope)[0] != binding or
            _selection(state, binding)[2:] != (raw, file_id) or
            registry._sqlite_identity(ledger, private=True) != expected_file):
        _fail()
    result = execute(active, ledger.parent, "run-managed", budget=budget)
    calls = result["synthetic_upstream_calls"]
    if not registry._integer(calls):
        _fail()
    report = _report("run-managed", value, before)
    report.update(budget_before=_budget_view(result["budget_before"]),
                  budget_after=_budget_view(result["budget_after"]),
                  decisions=_decisions(result, active), synthetic_upstream_calls=calls)
    return report


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "CloudForge: invalid arguments\n")


def main(argv=None):
    parser = _Parser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="action", required=True, parser_class=_Parser)
    actions = {"init": init, "promote": promote, "rollback": rollback, "run-managed": run_managed}
    for action in actions:
        command = commands.add_parser(action, allow_abbrev=False)
        for name in ("monitor-db", "budget-root", "state-dir"):
            command.add_argument("--" + name, type=Path, required=True)
        for name in ("project", "environment"):
            command.add_argument("--" + name, required=True)
        if action in {"init", "promote"}:
            command.add_argument("--profile", type=Path, required=True)
    arguments = vars(parser.parse_args(argv))
    action = arguments.pop("action")
    try:
        report = actions[action](**arguments)
    except (OSError, HTTPException, sqlite3.Error, BudgetStorageError, ValueError, TypeError,
            KeyError, OverflowError, RecursionError):
        print("CloudForge: scoped rehearsal stopped; no automatic reset", file=sys.stderr)
        return 1
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
