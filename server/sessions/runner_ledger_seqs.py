"""The edge's per-host acked ledger-journal seq.

``{host: highest seq of that runner's ledger journal the primary has applied}``, persisted so a
restart neither re-applies nor loses runner deltas. Lives in the store dir, 0600, written
atomically.
"""
from __future__ import annotations

import json
import logging

from viberpit import paths
from viberpit.creds import write_json_secure

log = logging.getLogger(__name__)


def _path():
    return paths.store_dir() / "runner-ledger-seqs.json"


def load() -> dict[str, int]:
    """The persisted watermarks, or ``{}`` when the file is absent or unreadable. A corrupt
    file is a WARNING, never an error: starting over at 0 only re-applies runner deltas, which
    the per-field merge makes harmless, whereas raising would stop the whole credential push."""
    path = _path()
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text())
        if not isinstance(raw, dict):
            raise ValueError("not a JSON object")
        return {str(h): int(s) for h, s in raw.items()}
    except (OSError, ValueError, TypeError):
        log.warning("runner ledger seqs unreadable; starting from 0 path=%s", path, exc_info=True)
        return {}


def save(seqs: dict[str, int]) -> None:
    write_json_secure(_path(), dict(seqs))
