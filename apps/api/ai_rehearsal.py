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

from apps.api.ai_budget import MAX_BUDGET, MODEL_POLICY
from apps.api.ai_budget_store import SQLiteBudget, BudgetStorageError
from apps.api.ai_gateway import SCENARIOS, InvalidInput, decode, gateway_demo, request, usage_snapshot, metrics_snapshot

MAX_CONFIG_BYTES = 2048
LEDGER_NAME = "budget.sqlite"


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

    def digest(self):
        normalized = {"version": 1, "scenario": self.scenario,
                      "budget_credits": self.budget, "requests": self.requests}
        return hashlib.sha256(json.dumps(normalized, sort_keys=True,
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


def execute(profile, directory, action):
    ledger = ledger_path(directory)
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
    parser.add_argument("action", choices=("init", "run"))
    parser.add_argument("--profile", required=True, type=Path)
    parser.add_argument("--state-dir", required=True, type=Path)
    args = parser.parse_args()
    try:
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
