"""Per-field delta journal of a worker's ``ledger.json`` writes.

On a worker host the ledger file is host-local, so the primary has to learn what the
worker wrote. ``ledger.locked_ledger`` diffs the account map around every write
(:func:`diff_accounts`), keeps the fields a worker may own, and appends them here; a
later RPC ack ships the pending records to the primary, which acknowledges by ``seq``.
:meth:`LedgerJournal.replay` re-applies unacknowledged records over a freshly
materialized store view so a local write is never lost to a refresh.

Record shape: ``{"seq", "ts", "account", "field", "value", "generation"?}``. A ``None``
value means the field was deleted. ``generation`` rides on ``status`` records only, so
the primary can drop a status written against a superseded credential.

This module must not import ``ledger`` (``ledger`` imports it). Values are never logged.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import tempfile
import threading
from collections.abc import Callable, Mapping
from pathlib import Path

from .credential_envelope import state_dir

_FILE = "ledger-journal.json"

WORKER_WRITABLE_FIELDS = frozenset(
    {"status", "reservationUntil", "usage", "usageFetchFails", "usageFetchCooldownUntil"})
WORKER_STATUSES = frozenset({"ok", "needs-reauth", "org-denied"})


def diff_accounts(
    before: Mapping, after: Mapping, *, now: float,
    generation_for: Callable[[str], int | None],
) -> tuple[list[dict], list[tuple[str, str]]]:
    """Return ``(records, refused)`` for the account-level change ``before`` -> ``after``.

    Appearing accounts diff against ``{}``; a vanished account counts as every field set
    to ``None`` (a worker never removes accounts, so only writable fields survive).
    """
    records: list[dict] = []
    refused: list[tuple[str, str]] = []
    for account in sorted(set(before) | set(after)):
        old = before.get(account) or {}
        new = after.get(account) or {}
        for field in sorted(set(old) | set(new)):
            if field in new and field in old and new[field] == old[field]:
                continue
            if field not in new and field not in old:
                continue
            value = new.get(field)
            if field not in WORKER_WRITABLE_FIELDS or (
                    field == "status" and value not in WORKER_STATUSES):
                refused.append((account, field))
                continue
            rec: dict = {"ts": now, "account": account, "field": field, "value": value}
            if field == "status":
                rec["generation"] = generation_for(account)
            records.append(rec)
    return records, refused


class LedgerJournal:
    """Restart-safe, 0600 journal with a monotonic ``seq`` that is never reused."""

    def __init__(self, directory: Path | None = None) -> None:
        self._dir = directory
        self._lock = threading.Lock()

    @property
    def _path(self) -> Path:
        return (self._dir or state_dir()) / _FILE

    @contextlib.contextmanager
    def _locked(self):
        """Serialize every reader/writer on the host: thread lock + flock on a stable sibling.

        Several processes (daemon, CLI, helpers) journal on one worker host, so state is
        reloaded from disk under the lock rather than trusted from memory.
        """
        path = self._path
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        with self._lock:
            fd = os.open(str(path.with_name(path.name + ".lock")),
                         os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                os.close(fd)  # closing releases the flock

    def _read(self) -> tuple[list[dict], int]:
        """The journal's records and next seq; a missing file is an empty journal.

        Anything else (an unreadable or corrupt file) raises: ``append``/``ack`` would
        otherwise overwrite pending records with an empty journal and lose them silently.
        """
        try:
            text = self._path.read_text()
        except FileNotFoundError:
            return [], 1
        try:
            raw = json.loads(text)
            return list(raw["records"]), int(raw["next_seq"])
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"ledger journal {self._path.name} is corrupt") from exc

    def _write(self, records: list[dict], next_seq: int) -> None:
        path = self._path
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".ledger-journal-")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump({"next_seq": next_seq, "records": records}, f)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    def append(self, records: list[dict]) -> None:
        if not records:
            return
        with self._locked():
            current, next_seq = self._read()
            added = []
            for rec in records:
                added.append({**rec, "seq": next_seq})
                next_seq += 1
            self._write(current + added, next_seq)

    def pending(self) -> list[dict]:
        with self._locked():
            return [dict(r) for r in self._read()[0]]

    def ack(self, seq: int) -> int:
        """Drop records ``<= seq``; return how many remain."""
        with self._locked():
            current, next_seq = self._read()
            kept = [r for r in current if r["seq"] > seq]
            self._write(kept, next_seq)
            return len(kept)

    def replay(self, led: dict) -> None:
        """Apply pending records onto ``led["accounts"]``; a ``None`` value deletes the field."""
        accounts = led.setdefault("accounts", {})
        for rec in self.pending():
            if rec["value"] is None:
                if rec["account"] in accounts:
                    accounts[rec["account"]].pop(rec["field"], None)
            else:
                accounts.setdefault(rec["account"], {})[rec["field"]] = rec["value"]


_JOURNAL: LedgerJournal | None = None
_JOURNAL_LOCK = threading.Lock()


def runner_journal() -> LedgerJournal:
    """The process-wide journal (lazy so importing never touches the disk)."""
    global _JOURNAL
    with _JOURNAL_LOCK:
        if _JOURNAL is None:
            _JOURNAL = LedgerJournal()
        return _JOURNAL


def reset_runner_journal() -> None:
    """Drop the process-wide journal (tests)."""
    global _JOURNAL
    with _JOURNAL_LOCK:
        _JOURNAL = None
