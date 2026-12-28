"""Run a finite, declaratively configured synthetic AI environment on loopback.

Configuration contains only synthetic fixture names, model names and fictional
credits. Explicit init is separate from run; a lost ledger is never recreated.
"""
import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import tempfile

from apps.api.ai_budget import MAX_BUDGET, MODEL_POLICY
from apps.api.ai_budget_store import SQLiteBudget, BudgetStorageError
from apps.api.ai_gateway import SCENARIOS, InvalidInput, decode, gateway_demo, request, usage_snapshot, metrics_snapshot

MAX_CONFIG_BYTES = 2048
LEDGER_NAME = "budget.sqlite"
SELECTION_NAME = "selection.json"
MAX_SELECTION_BYTES = 8192


class RehearsalError(ValueError):
    pass


@dataclass(frozen=True)
class Profile:
    scenario: str
    budget: int
    requests: tuple

    @classmethod
    def load(cls, path):
        try:
            with Path(path).open("rb") as stream:
                raw = stream.read(MAX_CONFIG_BYTES + 1)
            if len(raw) > MAX_CONFIG_BYTES:
                raise RehearsalError("invalid_profile")
            data = decode(raw)
        except (OSError, InvalidInput):
            raise RehearsalError("invalid_profile") from None
        return cls.from_data(data)

    @classmethod
    def from_data(cls, data):
        if (type(data) is not dict or
                set(data) != {"version", "scenario", "budget_credits", "requests"} or
                type(data["version"]) is not int or data["version"] != 1 or
                type(data["scenario"]) is not str or data["scenario"] not in SCENARIOS or
                type(data["budget_credits"]) is not int or
                not 0 <= data["budget_credits"] <= MAX_BUDGET or
                type(data["requests"]) is not list or not 1 <= len(data["requests"]) <= 10 or
                any(type(m) is not str or m not in MODEL_POLICY for m in data["requests"])):
            raise RehearsalError("invalid_profile")
        return cls(data["scenario"], data["budget_credits"], tuple(data["requests"]))

    def normalized(self):
        return {"version": 1, "scenario": self.scenario,
                "budget_credits": self.budget, "requests": list(self.requests)}

    def digest(self):
        return hashlib.sha256(json.dumps(self.normalized(), sort_keys=True,
                                         separators=(",", ":")).encode()).hexdigest()


def ledger_path(directory):
    # Only a caller-created, private directory owned by this Unix user. Parent
    # directories are trusted; this is not a sandbox against a malicious owner.
    p = Path(directory).absolute()
    try:
        info = p.lstat()
    except OSError:
        raise RehearsalError("state_directory_unavailable") from None
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or
            stat.S_IMODE(info.st_mode) & 0o077):
        raise RehearsalError("state_directory_not_private")
    ledger = p / LEDGER_NAME
    if ledger.exists() or ledger.is_symlink():
        info = ledger.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or
                stat.S_IMODE(info.st_mode) & 0o077 or info.st_nlink != 1):
            raise RehearsalError("ledger_not_private")
    return ledger


def private_regular(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or
            stat.S_IMODE(info.st_mode) & 0o077 or info.st_nlink != 1):
        raise RehearsalError("file_not_private")
    return info


def no_link_path(path):
    path = Path(path).absolute()
    if ".." in path.parts:
        raise RehearsalError("parent_traversal")
    for parent in reversed(path.parents):
        if not stat.S_ISDIR(parent.lstat().st_mode):
            raise RehearsalError("invalid_parent")
    return path


def exists(path):
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False


def revision(profile):
    return {"profile": profile.normalized(), "sha256": profile.digest()}


def validated_revision(value):
    if type(value) is not dict or set(value) != {"profile", "sha256"}:
        raise RehearsalError("invalid_revision")
    profile = Profile.from_data(value["profile"])
    if value["sha256"] != profile.digest():
        raise RehearsalError("invalid_revision_digest")
    return profile


def read_selection(path):
    private_regular(path)
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_SELECTION_BYTES + 1)
        if len(raw) > MAX_SELECTION_BYTES:
            raise RehearsalError("invalid_selection")
        selection = decode(raw)
    except InvalidInput:
        raise RehearsalError("invalid_selection") from None
    if (type(selection) is not dict or
            set(selection) != {"version", "ledger", "active", "previous"} or
            type(selection["version"]) is not int or selection["version"] != 1):
        raise RehearsalError("invalid_selection")
    active = validated_revision(selection["active"])
    previous = (None if selection["previous"] is None else
                validated_revision(selection["previous"]))
    binding = selection["ledger"]
    if (type(binding) is not dict or
            set(binding) != {"identity", "cap", "dev", "ino"} or
            type(binding["identity"]) is not str or
            len(binding["identity"]) != 32 or
            any(ch not in "0123456789abcdef" for ch in binding["identity"]) or
            any(type(binding[key]) is not int or binding[key] < 0
                for key in ("cap", "dev", "ino")) or
            active.budget != binding["cap"] or
            (previous is not None and
             (previous.budget != binding["cap"] or previous.digest() == active.digest()))):
        raise RehearsalError("invalid_selection_binding")
    return selection, active


def bound_budget(ledger, cap, expected=None):
    info = private_regular(ledger)
    budget = SQLiteBudget(ledger, cap, create=False)
    actual = {"identity": budget.identity, "cap": cap,
              "dev": info.st_dev, "ino": info.st_ino}
    if expected is not None and actual != expected:
        raise RehearsalError("ledger_binding_mismatch")
    return budget, actual


def publish_selection(path, selection):
    payload = json.dumps(selection, sort_keys=True, separators=(",", ":")).encode()
    if len(payload) > MAX_SELECTION_BYTES:
        raise RehearsalError("invalid_selection")
    fd, name = tempfile.mkstemp(prefix=".selection-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        # Single trusted operator; one atomic publication of both revisions.
        os.replace(name, path)
    finally:
        if os.path.lexists(name):
            os.unlink(name)


def managed(directory, action, source=None):
    directory = no_link_path(directory)
    ledger = ledger_path(directory)
    path = directory / SELECTION_NAME
    if action == "promote":
        source = no_link_path(source)
        private_regular(source)
        proposed = Profile.load(source)
    else:
        proposed = None
    if exists(path):
        selection, active = read_selection(path)
        budget, _ = bound_budget(ledger, active.budget, selection["ledger"])
    elif action == "promote":
        budget, binding = bound_budget(ledger, proposed.budget)
        selection = {"version": 1, "ledger": binding,
                     "active": revision(proposed), "previous": None}
        active = None
    else:
        raise RehearsalError("selection_missing")
    if action == "run-managed":
        return execute(active, directory, action, budget=budget)
    if action == "rollback":
        if selection["previous"] is None:
            raise RehearsalError("no_previous_revision")
        selection["active"], selection["previous"] = (
            selection["previous"], selection["active"])
    elif active is not None:
        if proposed.budget != active.budget or proposed.digest() == active.digest():
            raise RehearsalError("invalid_promotion")
        selection["previous"], selection["active"] = selection["active"], revision(proposed)
    before = budget.snapshot()
    publish_selection(path, selection)
    return {"synthetic": True, "action": action,
            "profile_sha256": selection["active"]["sha256"],
            "previous_profile_sha256": (None if selection["previous"] is None
                                        else selection["previous"]["sha256"]),
            "budget_before": before, "budget_after": before,
            "synthetic_upstream_calls": 0}


def execute(profile, directory, action, *, budget=None):
    ledger = ledger_path(directory)
    if budget is None:
        if exists(ledger.parent / SELECTION_NAME):
            raise RehearsalError("managed_selection_exists")
        budget = SQLiteBudget(ledger, profile.budget, create=action == "init")
    result = {"synthetic": True, "profile_sha256": profile.digest(),
              "action": action, "scenario": profile.scenario,
              "budget_before": budget.snapshot()}
    if action == "init":
        return result
    decisions = []
    with gateway_demo(profile.scenario, budget=budget) as (port, token, fixture):
        for model in profile.requests:
            status, decision = request(port, token, model)
            # Ledger corruption/unknown internal errors are not successful rehearsal.
            if decision.get("error"):
                raise RehearsalError("gateway_operational_failure")
            decisions.append({"http_status": status, "model": model,
                              "outcome": decision["status"], "attempts": decision["attempts"],
                              "charge_state": decision["charge_state"]})
        usage_status, after = usage_snapshot(port, token)
        metrics_status, metrics = metrics_snapshot(port, token)
        if usage_status != 200 or metrics_status != 200:
            raise RehearsalError("gateway_observation_failed")
        result.update(decisions=decisions, budget_after=after, metrics=metrics,
                      synthetic_upstream_calls=len(fixture.calls))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("init", "run", "promote", "rollback", "run-managed"))
    parser.add_argument("--profile", type=Path)
    parser.add_argument("--state-dir", required=True, type=Path)
    args = parser.parse_args()
    try:
        if (args.profile is not None) != (args.action in {"init", "run", "promote"}):
            raise RehearsalError("invalid_action_profile")
        if args.action in {"promote", "rollback", "run-managed"}:
            report = managed(args.state_dir, args.action, args.profile)
        else:
            profile = Profile.load(args.profile)
            report = execute(profile, args.state_dir, args.action)
    except (RehearsalError, BudgetStorageError, OSError, ValueError):
        # Avoid echoing paths, contents, secrets or unexpected storage details.
        print("rehearsal_failed: validate profile and private ledger; never reset automatically",
              file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
