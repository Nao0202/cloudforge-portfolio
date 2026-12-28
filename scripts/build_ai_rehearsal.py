"""Build a deterministic, local-only synthetic AI rehearsal zipapp."""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import zipfile


MODULES = (
    "ai_budget",
    "ai_budget_store",
    "ai_gateway",
    "ai_metrics",
    "ai_prometheus",
    "ai_rehearsal",
)
ENTRYPOINT = b"from apps.api.ai_rehearsal import main\nraise SystemExit(main())\n"


def absolute_path(path):
    path = Path(path)
    if ".." in path.parts:
        raise ValueError("parent traversal")
    return path if path.is_absolute() else Path.cwd() / path


def check_directory(path):
    """Check each existing component without resolving symbolic links."""
    for directory in (*reversed(path.parents), path):
        if not stat.S_ISDIR(directory.lstat().st_mode):
            raise ValueError("directory required")


def archive_bytes(source_root):
    root = absolute_path(source_root)
    check_directory(root)
    if root.lstat().st_uid != os.getuid():
        raise ValueError("source owner")
    check_directory(root / "apps" / "api")
    entries = {
        "__main__.py": ENTRYPOINT,
        "apps/__init__.py": b"",
        "apps/api/__init__.py": b"",
    }
    for name in MODULES:
        entry = f"apps/api/{name}.py"
        source = root / entry
        if not stat.S_ISREG(source.lstat().st_mode):
            raise ValueError("regular source required")
        entries[entry] = source.read_bytes()

    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED) as archive:
        for entry in sorted(entries):
            info = zipfile.ZipInfo(entry, (1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | 0o644) << 16
            info.compress_type = zipfile.ZIP_STORED
            archive.writestr(info, entries[entry])
    return output.getvalue()


def build(source_root, output_path):
    destination = absolute_path(output_path)
    check_directory(destination.parent)
    if destination.parent.lstat().st_uid != os.getuid():
        raise ValueError("output owner")
    try:
        destination.lstat()
    except FileNotFoundError:
        pass
    else:
        raise ValueError("output already exists")

    data = archive_bytes(source_root)
    # Stage complete bytes in the destination directory. A hard link publishes
    # atomically without replacing any existing regular file or symbolic link.
    # Source and output directories must have a trusted, non-racing owner.
    fd, name = tempfile.mkstemp(prefix=".ai-rehearsal-", dir=destination.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(name, destination, follow_symlinks=False)
    finally:
        os.unlink(name)
    return {"sha256": hashlib.sha256(data).hexdigest(),
            "entries": len(MODULES) + 3}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        result = build(args.source_root, args.output)
    except (OSError, ValueError, zipfile.BadZipFile):
        print("package_failed: validate source and new output in trusted directories",
              file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
