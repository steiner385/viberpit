"""Append-aware byte cache for Claude transcript ``.jsonl`` files (#3728).

The daemon parses whole transcripts many times a minute: the background sweeps
(titling, summaries, goal checks) call ``transcript_window`` / ``replay_events``,
and ``replay._parse_transcript`` reads the entire file every time even for
``limit=1``. On dobby the transcripts live on an sshfs mount with ``dir_cache=no``
and ``attr_timeout=0``, so every one of those reads crossed the LAN. That came to
~317 GB in 19 hours for one 68 MB transcript parsed ~2.5x/min.

Transcripts are append-only. The CLI's compaction, rewind and ``/model`` records
are all new lines, never rewrites. So this module keeps each file's bytes and, on
the next read, ``stat``s it and fetches only the bytes appended since, plus a
``_VERIFY_BYTES`` (4 KiB) overlap before the old end. An unchanged 68 MB transcript
costs a ``stat`` and a 4 KiB read, not 68 MB.

Correctness does not rest on the append-only assumption alone. A shrink or an inode
change triggers a full re-read, and the overlap must match the cached copy byte for
byte, or the file was rewritten in place and is re-read whole. The overlap is checked
even when the size is unchanged, because ``mtime`` cannot be trusted for that check:
ext4 updates it in jiffies, so a same-size rewrite within a few ms keeps the old
``mtime``.

Bounded by total bytes (LRU): ``VIBERPIT_TRANSCRIPT_CACHE_MB``, default 256. A
single file larger than the budget is read directly and never cached. Setting the
knob to ``0`` disables the cache. Entries are immutable ``bytes`` replaced wholesale
under a lock, so a reader holding an old value is never disturbed by a concurrent
refresh on another ``asyncio.to_thread`` worker.
"""
from __future__ import annotations

import json
import os
import threading
from collections import OrderedDict
from collections.abc import Iterator
from dataclasses import dataclass

from server.config import env_float

# Bound at import time, like the other replay knobs. Tests patch ``_budget_bytes``.
_budget_bytes = int(env_float("VIBERPIT_TRANSCRIPT_CACHE_MB", 256.0, minimum=0.0) * 1024 * 1024)

# Overlap re-read on every cached hit to detect an in-place rewrite. A rewritten
# transcript whose 4 KiB before the old end are byte-identical is not a realistic case.
_VERIFY_BYTES = 4096


@dataclass(frozen=True)
class _Entry:
    ino: int
    dev: int
    data: bytes


_lock = threading.Lock()
_entries: OrderedDict[str, _Entry] = OrderedDict()
_total = 0


def clear() -> None:
    """Drop every cached transcript (tests, and any explicit invalidation)."""
    global _total
    with _lock:
        _entries.clear()
        _total = 0


def cached_bytes() -> int:
    """Total bytes currently held (tests / diagnostics)."""
    with _lock:
        return _total


def _store(path: str, entry: _Entry | None) -> None:
    global _total
    with _lock:
        old = _entries.pop(path, None)
        if old is not None:
            _total -= len(old.data)
        if entry is None or len(entry.data) > _budget_bytes:
            return
        _entries[path] = entry
        _total += len(entry.data)
        while _total > _budget_bytes and _entries:
            _, evicted = _entries.popitem(last=False)
            _total -= len(evicted.data)


def _get(path: str) -> _Entry | None:
    with _lock:
        entry = _entries.get(path)
        if entry is not None:
            _entries.move_to_end(path)
        return entry


def read_transcript_bytes(path: str) -> bytes | None:
    """The full contents of *path*, or None if it is missing or unreadable.

    Reads only what was appended since the last call for the same path, when that
    is provably safe; see the module docstring."""
    try:
        f = open(path, "rb")
    except OSError:
        _store(path, None)
        return None
    with f:
        try:
            st = os.fstat(f.fileno())
            prev = _get(path)
            if (prev is not None and prev.ino == st.st_ino and prev.dev == st.st_dev
                    and st.st_size >= len(prev.data)):
                data = _read_appended(f, prev.data)
                if data is not None:
                    if data is not prev.data:
                        _store(path, _Entry(st.st_ino, st.st_dev, data))
                    return data
            f.seek(0)
            data = f.read()
        except OSError:
            _store(path, None)
            return None
    # The entry's size is what was actually read, not st_size: a writer may have
    # appended between fstat and read, and the next call must fetch from there.
    _store(path, _Entry(st.st_ino, st.st_dev, data))
    return data


def _read_appended(f, prev: bytes) -> bytes | None:
    """*prev* plus whatever was appended after it (*prev* itself when nothing was),
    or None if the overlap does not match: the file was rewritten in place, and
    the caller falls back to a full read."""
    size = len(prev)
    overlap = min(_VERIFY_BYTES, size)
    f.seek(size - overlap)
    chunk = f.read()
    if chunk[:overlap] != prev[size - overlap:]:
        return None
    if len(chunk) == overlap:
        return prev
    return prev + chunk[overlap:]


def iter_jsonl(path: str) -> Iterator[dict]:
    """Yield the well-formed JSON objects of the transcript at *path*, skipping
    blank/garbage lines; nothing if it is missing or unreadable.

    THE transcript line reader: ``replay`` and ``background_tasks`` both route
    through here so each re-read fetches only the appended tail (#3728). Lines are
    decoded one at a time off the shared cached ``bytes`` (never split into a list),
    so only one raw entry is alive at a time (#2885)."""
    data = read_transcript_bytes(path)
    if not data:
        return
    pos, n = 0, len(data)
    while pos < n:
        nl = data.find(b"\n", pos)
        end = n if nl < 0 else nl
        raw = data[pos:end].strip()
        pos = end + 1
        if not raw:
            continue
        try:
            o = json.loads(raw.decode("utf-8", errors="ignore"))
        except json.JSONDecodeError:
            continue
        if isinstance(o, dict):
            yield o
