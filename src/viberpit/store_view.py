"""The runner-side cache of the primary's account store view, materialized into ``root()``.

A worker host no longer mounts the primary's ``~/.claude-accounts``. The primary pushes the
non-secret *store view* (manifest, config, ledger, per-account ``.claude.json`` captures, the
shared allowlist overlay, MCP client registrations) over RPC, and this module caches it
host-locally and **materializes it into the real files** under ``paths.root()``. Every existing
reader (``account_registry.load_manifest``, ``config.load_config``, ``ledger.read_ledger``,
``configdir.compose_claude_json``, ``creds.read_mcp_clients``) keeps reading its one file
unchanged — one reader per file, no parallel "view-aware" read path (constitution VI).

The view is *leased*: ``sync`` records when it arrived and for how long it may be trusted, and
:meth:`StoreViewStore.renew` extends that lease on every push tick whose ``store_digest`` equals
the held one (the full view rides only when the digest changes). A lapsed lease
(:meth:`StoreViewStore.is_stale`) is reported — the RPC handler logs a throttled WARNING — but
never refuses a launch: an edge that is alive but withholding the view must not become a launch
outage, and a dead edge already fails closed through the envelope lease.

Materializing is serialized: one process-wide lock around :meth:`StoreViewStore.materialize`,
unique temp names per write, and ``ledger.json`` replaced under the ledger flock
(:func:`ledger.replace_accounts_locked`) so a concurrent ``locked_ledger`` holder can neither
write back a pre-view ledger nor be hidden by it. Whether to materialize at all (only into a
host-local ``root()``) is the server-side caller's decision. Credentials are never part of the
view: no ``store/*.cred.json``, ``store/oat/`` or ``store/copilot/`` is ever written here. Logs
never carry values.
"""
from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import logging
import os
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from . import fleet_role, ledger, paths
from .credential_envelope import state_dir

log = logging.getLogger(__name__)

_CACHE_FILE = "store-view.json"
VIEW_KEYS = ("manifest", "config", "ledger", "claude_json", "claude_shared", "mcp_clients")
#: How often a standing store-view condition (withheld, unreadable, rejected, stale) may WARN.
VIEW_WARN_WINDOW_S = 300.0
# One materialize at a time per process: the RPC handler and the boot pass share the files.
_MATERIALIZE_LOCK = threading.Lock()


def digest(view: Mapping) -> str:
    """sha256 hex of the canonical JSON over the VIEW_KEYS only (never a ``digest`` key)."""
    body = {k: view[k] for k in VIEW_KEYS}
    return hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _validated(view: Mapping) -> dict:
    for key in VIEW_KEYS:
        if not isinstance(view.get(key), dict):
            raise ValueError(f"store view key {key!r} is missing or not a mapping")
    accounts = view["manifest"].get("accounts")
    known = accounts if isinstance(accounts, dict) else {}
    for name in view["claude_json"]:
        # The manifest alone defines the account set; a name is also a filename under store/.
        if (not isinstance(name, str) or not name or name.startswith(".") or ".." in name
                or any(c in name for c in "/\\\0") or name not in known):
            raise ValueError(f"store view claude_json key {name!r} is not a manifest account name")
    return {k: copy.deepcopy(view[k]) for k in VIEW_KEYS}


def _write_if_changed(path: Path, data: bytes) -> bool:
    """Atomically write ``data`` at ``0600`` unless the file already holds exactly it."""
    try:
        if path.read_bytes() == data:
            return False
    except OSError:
        pass
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")  # 0600
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return True


def _json_bytes(obj: object) -> bytes:
    return json.dumps(obj, indent=2, sort_keys=True).encode()


class StoreViewStore:
    """Holds the last pushed store view + its lease; rewrites its cache only on change."""

    def __init__(self, directory: Path | None = None) -> None:
        self._dir = directory
        self._lock = threading.Lock()
        self._view: dict | None = None  # None until the first sync
        self._digest: str | None = None
        self._synced_at = 0.0
        self._lease_s = 0.0
        self._primary = ""
        self._load()

    @property
    def _path(self) -> Path:
        return (self._dir or state_dir()) / _CACHE_FILE

    def _load(self) -> None:
        try:
            raw = json.loads(self._path.read_text())
            view = _validated(raw["view"])
            self._synced_at = float(raw["synced_at"])
            self._lease_s = float(raw["lease_s"])
            self._primary = str(raw.get("primary") or "")
            self._view, self._digest = view, digest(view)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            self._view, self._digest = None, None
            self._synced_at = self._lease_s = 0.0
            self._primary = ""

    def _persist(self) -> None:
        path = self._path
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        payload = {
            "synced_at": self._synced_at, "lease_s": self._lease_s, "primary": self._primary,
            "digest": self._digest, "view": self._view,
        }
        _write_if_changed(path, json.dumps(payload).encode())

    def sync(self, view: Mapping, lease_s: float, *, primary: str = "",
             now: float | None = None) -> str:
        """Take a push from the primary and renew the lease; return the local digest.

        Only VIEW_KEYS are kept (a wire ``digest`` is dropped; the held one is always computed
        here). The cache file is rewritten on every sync because the lease clock moves; the
        in-memory state is updated only after the write succeeds.
        """
        clean = _validated(view)
        with self._lock:
            held = (self._view, self._digest, self._synced_at, self._lease_s, self._primary)
            self._view, self._digest = clean, digest(clean)
            self._synced_at = time.time() if now is None else now
            self._lease_s, self._primary = float(lease_s), primary
            try:
                self._persist()
            except BaseException:
                (self._view, self._digest, self._synced_at,
                 self._lease_s, self._primary) = held
                raise
            return self._digest

    def renew(self, digest_: str, lease_s: float, *, now: float | None = None) -> bool:
        """Extend the lease when *digest_* (the edge's current one) equals the held digest.

        The edge sends its digest every push tick but the full view only on a change, so this
        is what keeps an unchanged view from reading as stale. False (nothing renewed) before
        the first sync or on a mismatch — the full view is then on its way.
        """
        with self._lock:
            if self._view is None or digest_ != self._digest:
                return False
            held = (self._synced_at, self._lease_s)
            self._synced_at = time.time() if now is None else now
            self._lease_s = float(lease_s)
            try:
                self._persist()
            except BaseException:
                self._synced_at, self._lease_s = held
                raise
            return True

    def view(self) -> dict | None:
        with self._lock:
            return None if self._view is None else copy.deepcopy(self._view)

    def held_digest(self) -> str | None:
        with self._lock:
            return self._digest

    def primary(self) -> str:
        with self._lock:
            return self._primary

    def synced_at(self) -> float | None:
        """When the held view last arrived (epoch seconds), or None before the first sync."""
        with self._lock:
            return None if self._view is None else self._synced_at

    def is_stale(self, now: float | None = None) -> bool:
        """True until the first sync, and once the lease has lapsed (reported, not enforced)."""
        with self._lock:
            if self._view is None:
                return True
            t = time.time() if now is None else now
            return t - self._synced_at > self._lease_s

    def materialize(self, *, replay: Callable[[dict], None] | None = None) -> list[str]:
        """Write the held view into the real files; return those written (relative to root).

        Unchanged files are skipped, stale ``store/<acct>.claude.json`` captures the view no
        longer lists are removed, and the ``.runner-view`` sentinel is (re)written last.
        ``ledger.json`` is replaced under the ledger flock with ``replay`` applied there
        (:func:`ledger.replace_accounts_locked`); the whole call holds a process-wide lock.
        The caller must have established that ``root()`` is host-local.
        """
        with _MATERIALIZE_LOCK:
            view = self.view()
            if view is None:
                return []
            root = paths.ensure_root()
            store = paths.store_dir()
            store.mkdir(parents=True, exist_ok=True)
            os.chmod(store, 0o700)

            targets: list[tuple[Path, object]] = [
                (paths.accounts_manifest_path(), view["manifest"]),
                (paths.config_path(), view["config"]),
            ]
            targets += [(paths.store_claude_json_path(n), body)
                        for n, body in view["claude_json"].items()]
            targets += [(paths.shared_claude_json_path(), view["claude_shared"]),
                        (paths.shared_mcp_clients_path(), view["mcp_clients"])]

            written = [str(p.relative_to(root)) for p, body in targets
                       if _write_if_changed(p, _json_bytes(body))]
            if ledger.replace_accounts_locked(view["ledger"], replay):
                written.append(str(paths.ledger_path().relative_to(root)))

            keep = {paths.store_claude_json_path(n) for n in view["claude_json"]}
            for stale in store.glob("*.claude.json"):
                if stale not in keep:
                    stale.unlink(missing_ok=True)
                    log.info("store view: removed stale capture %s", stale.name)

            fleet_role.write_sentinel(self.primary())
            return written


_STORE: StoreViewStore | None = None
_STORE_LOCK = threading.Lock()


def runner_store_view() -> StoreViewStore:
    """The process-wide store view (lazy so importing never touches the disk)."""
    global _STORE
    with _STORE_LOCK:
        if _STORE is None:
            _STORE = StoreViewStore()
        return _STORE


def reset_runner_store_view() -> None:
    """Drop the process-wide store view (tests)."""
    global _STORE
    with _STORE_LOCK:
        _STORE = None
