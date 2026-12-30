"""Validate a fresh synthetic onboarding plan; never apply it."""
import json
import sys

from .ai_budget import MAX_BUDGET
from .ai_rehearsal import Profile
from .project_manifest import canonical_manifest
from . import scope_budget_registry as registry

MAX_CONFIG_BYTES = 32 * 1024


def _blocked():
    return {"synthetic": True, "state": "blocked", "unit": "fictional_credits",
            "manifest_sha256": None, "manifest": None, "allocations": None,
            "selection": None, "apply_allowed": False}


def _keys(value, fields):
    if type(value) is not dict or set(value) != set(fields):
        raise ValueError("invalid plan")


def _constant(_value):
    raise ValueError("invalid JSON constant")


def validate_plan(value):
    """Return normalized components accepted by the existing validators."""
    _keys(value, ("version", "manifest", "allocations", "selection"))
    if type(value["version"]) is not int or value["version"] != 1:
        raise ValueError("invalid plan version")
    manifest, _, digest = canonical_manifest(value["manifest"])
    known = {(row["project_id"], row["environment_id"])
             for row in manifest["services"]}
    allocations = value["allocations"]
    if type(allocations) is not list or not 1 <= len(allocations) <= 8:
        raise ValueError("invalid allocations")
    caps = {}
    for row in allocations:
        _keys(row, ("project_id", "environment_id", "cap"))
        scope = registry._scope(row["project_id"], row["environment_id"])
        if (scope not in known or scope in caps or
                not registry._integer(row["cap"], 0, MAX_BUDGET)):
            raise ValueError("invalid allocation")
        caps[scope] = row["cap"]
    selected = value["selection"]
    _keys(selected, ("project_id", "environment_id", "scenario", "requests"))
    scope = registry._scope(selected["project_id"], selected["environment_id"])
    if scope not in caps:
        raise ValueError("selection not allocated")
    profile = Profile.from_data(
        {"version": 1, "budget_credits": caps[scope],
         "scenario": selected["scenario"], "requests": selected["requests"]})
    return {
        "synthetic": True, "state": "validated", "unit": "fictional_credits",
        "manifest_sha256": digest, "manifest": manifest,
        "allocations": [{"project_id": p, "environment_id": e, "cap": cap}
                        for (p, e), cap in sorted(caps.items())],
        "selection": {"project_id": scope[0], "environment_id": scope[1],
                      "profile": profile.normalized(),
                      "profile_sha256": profile.digest()},
        "apply_allowed": False,
    }


def load_plan(path):
    """Only read the explicitly selected bounded ordinary JSON file."""
    raw, _ = registry._read_file(registry._path(path), size=MAX_CONFIG_BYTES,
                                 bounded=True, private=False)
    return validate_plan(json.loads(raw.decode("utf-8"),
                                    object_pairs_hook=registry._unique,
                                    parse_constant=_constant))


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    # Exact invocation prevents duplicated flags or reflected argument errors.
    if len(args) != 2 or args[0] != "--config" or not args[1] or args[1].startswith("-"):
        print(json.dumps(_blocked(), sort_keys=True, separators=(",", ":")))
        return 2
    try:
        result = load_plan(args[1])
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        print(json.dumps(_blocked(), sort_keys=True, separators=(",", ":")))
        return 1
    print(json.dumps(result, sort_keys=True, separators=(",", ":"), ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
