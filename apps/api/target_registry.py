"""Fixed synthetic inventory, not host discovery or an endpoint configuration API."""
import sqlite3

HOST = ("fixture-local", "synthetic", "Local HTTP fixture")
SERVICES = {"primary": "Primary HTTP route", "reference": "Reference HTTP route"}


def validate_targets(targets: tuple[str, ...]) -> None:
    if not targets or len(set(targets)) != len(targets) or any(
        target not in SERVICES for target in targets
    ):
        raise ValueError("invalid synthetic target registration")


def create_registry(db: sqlite3.Connection, targets: tuple[str, ...]) -> None:
    validate_targets(targets)
    db.execute("CREATE TABLE registry_hosts (id TEXT PRIMARY KEY NOT NULL, "
               "environment TEXT NOT NULL, display_name TEXT NOT NULL)")
    db.execute("CREATE TABLE registry_services (id TEXT PRIMARY KEY NOT NULL REFERENCES targets(id), "
               "host_id TEXT NOT NULL REFERENCES registry_hosts(id), display_name TEXT NOT NULL)")
    db.execute("INSERT INTO registry_hosts VALUES (?, ?, ?)", HOST)
    db.executemany("INSERT INTO registry_services VALUES (?, ?, ?)",
                   [(target, HOST[0], SERVICES[target]) for target in targets])
    db.execute("PRAGMA user_version = 1")


def read_registry(db: sqlite3.Connection, targets: list[str]) -> dict | None:
    """Validate the local registry, without guessing identities for old histories."""
    version = db.execute("PRAGMA user_version").fetchone()[0]
    tables = {row[0] for row in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name IN ('registry_hosts', 'registry_services')"
    )}
    if version == 0 and not tables:
        return None
    if version != 1 or tables != {"registry_hosts", "registry_services"}:
        raise ValueError("invalid synthetic registry schema")
    validate_targets(tuple(targets))
    hosts = [tuple(row) for row in db.execute(
        "SELECT id, environment, display_name FROM registry_hosts ORDER BY id")]
    services = [tuple(row) for row in db.execute(
        "SELECT id, host_id, display_name FROM registry_services ORDER BY id")]
    expected = [(target, HOST[0], SERVICES[target]) for target in sorted(targets)]
    if hosts != [HOST] or services != expected:
        raise ValueError("invalid synthetic registry records")
    return {
        "hosts": [dict(zip(("host_id", "environment", "display_name"), host)) for host in hosts],
        "services": [dict(zip(("service_id", "host_id", "display_name"), service))
                     for service in services],
    }
