"""Fixed synthetic inventory, not host discovery or an endpoint configuration API."""
import sqlite3

from .project_manifest import canonical_manifest, parse_manifest, target_id

HOST = ("fixture-local", "synthetic", "Local HTTP fixture")
SERVICES = {"primary": "Primary HTTP route", "reference": "Reference HTTP route"}
# One local fixture, separate logical businesses. Target identity stays globally unique.
SCOPES = (("primary", "project-a", "dev", "http"),
          ("reference", "project-b", "dev", "http"))
SCOPE_FIELDS = ("target", "project_id", "environment_id", "local_service_id")
REGISTRY_TABLES = {"registry_hosts", "registry_services"}


def validate_targets(targets: tuple[str, ...]) -> None:
    if not targets or len(set(targets)) != len(targets) or any(
        target not in SERVICES for target in targets
    ):
        raise ValueError("invalid synthetic target registration")


def validate_registry_targets(targets: tuple[str, ...], *, scoped: bool = False, manifest=None) -> None:
    if manifest is not None:
        value, _, _ = canonical_manifest(manifest)
        expected = tuple(target_id(row) for row in value['services'])
        if type(scoped) is not bool or scoped or len(targets) != len(expected) or set(targets) != set(expected):
            raise ValueError('conflicting manifest target registration')
        return
    validate_targets(targets)
    if type(scoped) is not bool or (scoped and set(targets) != set(SERVICES)):
        raise ValueError("scoped registration requires both fixed synthetic targets")


def create_registry(db: sqlite3.Connection, targets: tuple[str, ...], *, scoped: bool = False, manifest=None) -> None:
    validate_registry_targets(targets, scoped=scoped, manifest=manifest)
    value, canonical, digest = canonical_manifest(manifest) if manifest is not None else (None, None, None)
    labels = {target_id(row): SERVICES[row['fixture']] for row in value['services']} if value else SERVICES
    scope_rows = [(target_id(row), row['project_id'], row['environment_id'], row['local_service_id'])
                  for row in value['services']] if value else SCOPES
    db.execute("CREATE TABLE registry_hosts (id TEXT PRIMARY KEY NOT NULL, "
               "environment TEXT NOT NULL, display_name TEXT NOT NULL)")
    db.execute("CREATE TABLE registry_services (id TEXT PRIMARY KEY NOT NULL REFERENCES targets(id), "
               "host_id TEXT NOT NULL REFERENCES registry_hosts(id), display_name TEXT NOT NULL)")
    db.execute("INSERT INTO registry_hosts VALUES (?, ?, ?)", HOST)
    db.executemany("INSERT INTO registry_services VALUES (?, ?, ?)",
                   [(target, HOST[0], labels[target]) for target in targets])
    if scoped or value is not None:
        db.execute("CREATE TABLE registry_scopes (target TEXT PRIMARY KEY NOT NULL "
                   "REFERENCES registry_services(id), project_id TEXT NOT NULL, "
                   "environment_id TEXT NOT NULL, local_service_id TEXT NOT NULL, "
                   "UNIQUE(project_id, environment_id, local_service_id))")
        db.executemany("INSERT INTO registry_scopes VALUES (?, ?, ?, ?)", scope_rows)
    if value is not None:
        db.execute("CREATE TABLE registry_manifest (id INTEGER PRIMARY KEY CHECK(id=1), canonical_json TEXT NOT NULL, sha256 TEXT NOT NULL)")
        db.execute("INSERT INTO registry_manifest VALUES (1, ?, ?)", (canonical, digest))
    db.execute("PRAGMA user_version = " + ("3" if value is not None else "2" if scoped else "1"))


def read_registry(db: sqlite3.Connection, targets: list[str]) -> dict | None:
    """Validate the local registry, without guessing identities for old histories."""
    version = db.execute("PRAGMA user_version").fetchone()[0]
    tables = {row[0] for row in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name GLOB 'registry_*'"
    )}
    if version == 0 and not tables:
        validate_targets(tuple(targets))
        return None
    expected_tables = REGISTRY_TABLES | ({"registry_scopes"} if version in (2, 3) else set())
    if version == 3:
        expected_tables.add('registry_manifest')
    if version not in (1, 2, 3) or tables != expected_tables:
        raise ValueError("invalid synthetic registry schema")
    value = None
    if version == 3:
        evidence = [tuple(row) for row in db.execute('SELECT id, canonical_json, sha256 FROM registry_manifest')]
        if len(evidence) != 1 or evidence[0][0] != 1 or type(evidence[0][1]) is not str or type(evidence[0][2]) is not str:
            raise ValueError('invalid persisted manifest')
        if len(evidence[0][1]) > 16 * 1024:
            raise ValueError('invalid persisted manifest size')
        value = parse_manifest(evidence[0][1].encode('utf-8'))
        value, canonical, digest = canonical_manifest(value)
        if evidence[0] != (1, canonical, digest):
            raise ValueError('invalid persisted manifest binding')
    validate_registry_targets(tuple(targets), scoped=version == 2, manifest=value)
    labels = {target_id(row): SERVICES[row['fixture']] for row in value['services']} if value else SERVICES
    scope_rows = [(target_id(row), row['project_id'], row['environment_id'], row['local_service_id'])
                  for row in value['services']] if value else SCOPES
    hosts = [tuple(row) for row in db.execute(
        "SELECT id, environment, display_name FROM registry_hosts ORDER BY id")]
    services = [tuple(row) for row in db.execute(
        "SELECT id, host_id, display_name FROM registry_services ORDER BY id")]
    expected = [(target, HOST[0], labels[target]) for target in sorted(targets)]
    if hosts != [HOST] or services != expected:
        raise ValueError("invalid synthetic registry records")
    registry = {
        "hosts": [dict(zip(("host_id", "environment", "display_name"), host)) for host in hosts],
        "services": [dict(zip(("service_id", "host_id", "display_name"), service)) for service in services],
    }
    if version in (2, 3):
        scopes = [tuple(row) for row in db.execute(
            "SELECT target, project_id, environment_id, local_service_id "
            "FROM registry_scopes ORDER BY target")]
        if scopes != sorted(scope_rows):
            raise ValueError("invalid synthetic scope registration")
        registry["version"] = version
        registry["scopes"] = [dict(zip(SCOPE_FIELDS, scope)) for scope in scopes]
    if value is not None:
        registry["manifest"] = value
        registry["manifest_sha256"] = digest
    return registry
