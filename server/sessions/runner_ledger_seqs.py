"""The edge's per-host acked ledger-journal seq.

``{host: highest seq of that runner's ledger journal the primary has applied}``, persisted so a
restart neither re-applies nor loses runner deltas. Lives in the store dir, 0600, written
atomically.
"""
from __future__ import annotations

import json

from viberpit import paths
from viberpit.creds import write_json_secure


def _path():
    return paths.store_dir() / "runner-ledger-seqs.json"


def load() -> dict[str, int]:
    path = _path()
    if not path.exists():
        return {}
    return {str(h): int(s) for h, s in json.loads(path.read_text()).items()}


def save(seqs: dict[str, int]) -> None:
    write_json_secure(_path(), dict(seqs))
