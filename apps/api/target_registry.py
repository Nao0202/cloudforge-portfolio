"""Fixed synthetic inventory, not host discovery or an endpoint configuration API."""
import sqlite3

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


def validate_registry_targets(targets: tuple[str, ...], *, scoped: bool = False) -> None:
    validate_targets(targets)
    if type(scoped) is not bool or (scoped and set(targets) != set(SERVICES)):
        raise ValueError("scoped registration requires both fixed synthetic targets")


def create_registry(db: sqlite3.Connection, targets: tuple[str, ...], *, scoped: bool = False) -> None:
    validate_registry_targets(targets, scoped=scoped)
    db.execute("CREATE TABLE registry_hosts (id TEXT PRIMARY KEY NOT NULL, "
               "environment TEXT NOT NULL, display_name TEXT NOT NULL)")
    db.execute("CREATE TABLE registry_services (id TEXT PRIMARY KEY NOT NULL REFERENCES targets(id), "
               "host_id TEXT NOT NULL REFERENCES registry_hosts(id), display_name TEXT NOT NULL)")
    db.execute("INSERT INTO registry_hosts VALUES (?, ?, ?)", HOST)
    db.executemany("INSERT INTO registry_services VALUES (?, ?, ?)",
                   [(target, HOST[0], SERVICES[target]) for target in targets])
    if scoped:
        db.execute("CREATE TABLE registry_scopes (target TEXT PRIMARY KEY NOT NULL "
                   "REFERENCES registry_services(id), project_id TEXT NOT NULL, "
                   "environment_id TEXT NOT NULL, local_service_id TEXT NOT NULL, "
                   "UNIQUE(project_id, environment_id, local_service_id))")
        db.executemany("INSERT INTO registry_scopes VALUES (?, ?, ?, ?)", SCOPES)
    db.execute("PRAGMA user_version = " + ("2" if scoped else "1"))


def read_registry(db: sqlite3.Connection, targets: list[str]) -> dict | None:
    """Validate the local registry, without guessing identities for old histories."""
    version = db.execute("PRAGMA user_version").fetchone()[0]
    tables = {row[0] for row in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name GLOB 'registry_*'"
    )}
    if version == 0 and not tables:
        return None
    expected_tables = REGISTRY_TABLES | ({"registry_scopes"} if version == 2 else set())
    if version not in (1, 2) or tables != expected_tables:
        raise ValueError("invalid synthetic registry schema")
    validate_registry_targets(tuple(targets), scoped=version == 2)
    hosts = [tuple(row) for row in db.execute(
        "SELECT id, environment, display_name FROM registry_hosts ORDER BY id")]
    services = [tuple(row) for row in db.execute(
        "SELECT id, host_id, display_name FROM registry_services ORDER BY id")]
    expected = [(target, HOST[0], SERVICES[target]) for target in sorted(targets)]
    if hosts != [HOST] or services != expected:
        raise ValueError("invalid synthetic registry records")
    registry = {
        "hosts": [dict(zip(("host_id", "environment", "display_name"), host)) for host in hosts],
        "services": [dict(zip(("service_id", "host_id", "display_name"), service)) for service in services],
    }
    if version == 2:
        scopes = [tuple(row) for row in db.execute(
            "SELECT target, project_id, environment_id, local_service_id "
            "FROM registry_scopes ORDER BY target")]
        if scopes != sorted(SCOPES):
            raise ValueError("invalid synthetic scope registration")
        registry["version"] = 2
        registry["scopes"] = [dict(zip(SCOPE_FIELDS, scope)) for scope in scopes]
    return registry
