"""Bounded, canonical synthetic service registration; no destinations or credentials."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat

MAX_BYTES = 16 * 1024
FIELDS = ('project_id', 'environment_id', 'local_service_id', 'fixture')
ID = re.compile(r'[a-z][a-z0-9-]{0,31}', re.ASCII)
FIXTURES = {'primary', 'reference'}


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate manifest key')
        result[key] = value
    return result


def target_id(row):
    return '.'.join(row[key] for key in FIELDS[:3])


def normalize_manifest(value):
    if type(value) is not dict or set(value) != {'version', 'services'} or type(value['version']) is not int or value['version'] != 1:
        raise ValueError('invalid manifest version or keys')
    rows = value['services']
    if type(rows) is not list or not 1 <= len(rows) <= 8:
        raise ValueError('manifest must register 1–8 services')
    normalized = []
    seen = set()
    for row in rows:
        if type(row) is not dict or set(row) != set(FIELDS):
            raise ValueError('invalid manifest service keys')
        if any(type(row[k]) is not str or ID.fullmatch(row[k]) is None for k in FIELDS[:3]):
            raise ValueError('invalid manifest service identity')
        if type(row['fixture']) is not str or row['fixture'] not in FIXTURES:
            raise ValueError('invalid manifest fixture')
        target = target_id(row)
        if target in seen:
            raise ValueError('duplicate manifest service identity')
        seen.add(target)
        normalized.append({key: row[key] for key in FIELDS})
    return {'version': 1, 'services': sorted(normalized, key=target_id)}


def canonical_manifest(value):
    normalized = normalize_manifest(value)
    canonical = json.dumps(normalized, sort_keys=True, separators=(',', ':'), ensure_ascii=True)
    return normalized, canonical, hashlib.sha256(canonical.encode('ascii')).hexdigest()


def parse_manifest(raw):
    if type(raw) is not bytes or not 1 <= len(raw) <= MAX_BYTES:
        raise ValueError('manifest size exceeds limit or is empty')
    try:
        value = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as error:
        raise ValueError('invalid manifest JSON') from error
    return normalize_manifest(value)


def load_manifest(path: Path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or not 1 <= info.st_size <= MAX_BYTES:
            raise ValueError('manifest must be a bounded regular file')
        return parse_manifest(source.read(MAX_BYTES + 1))
