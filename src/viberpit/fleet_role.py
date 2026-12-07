"""The per-host fleet role — THE reader of ``VIBERPIT_DAEMON_ROLE``.

``primary`` (the default) runs every background loop, owns fleet-global
automation and is the one process that may refresh a Claude OAuth token;
``worker`` serves dispatched sessions only (#840) and reads shared account state
without ever rotating it (#852, #2625).

This lives in the core package rather than the server because both layers key
policy off the role: ``server.sessions.orchestrator`` gates its loops on it,
``viberpit.account_registry`` gates manifest writes on it and
``viberpit.accounts`` gates token refresh on it. Before this module two of those
read the env var themselves and disagreed on what an invalid value meant. Any
other value raises: silently falling back to ``primary`` would double-drive the
fleet on a typo, and silently becoming ``worker`` would quietly stop every
automation — both are worse than a loud failed boot.

The role is also a host-level fact: a runner host that has materialized its
account store writes a ``.runner-view`` sentinel under ``paths.root()``, and any
CLI process on that host — even one with no ``VIBERPIT_DAEMON_ROLE`` in its
environment — then reads as a worker. The sentinel is written by the store
materializer, so a CLI on a cut-over host cannot act as the primary. Only
``is_worker()`` consults it; ``daemon_role()`` stays env-only so a typo still
fails the boot loudly.

A sentinel whose ``primary`` names THIS host is ignored (ERROR, once per
process): only a runner's materializer writes one, so it can only have landed on
the primary through a shared mount, and honouring it would strip the primary of
its refresh authority and stop every credential push. An empty or garbled
sentinel still counts as present.
"""
from __future__ import annotations

import json
import logging
import os
import socket
import time
from pathlib import Path

ROLE_ENV = "VIBERPIT_DAEMON_ROLE"
PRIMARY = "primary"
WORKER = "worker"
SENTINEL_NAME = ".runner-view"

log = logging.getLogger(__name__)
_self_named_reported = False


def daemon_role() -> str:
    """Return this process's role: ``"primary"`` (default) or ``"worker"``."""
    role = os.environ.get(ROLE_ENV, PRIMARY).strip().lower()
    if role not in (PRIMARY, WORKER):
        raise ValueError(f"{ROLE_ENV}={role!r} — expected 'primary' or 'worker'")
    return role


def sentinel_path() -> Path:
    """The ``.runner-view`` sentinel: its presence marks this host as a worker."""
    from . import paths  # lazy: paths must not depend on fleet_role

    return paths.root() / SENTINEL_NAME


def write_sentinel(primary: str, now: float | None = None) -> None:
    """Mark this host as a runner view of ``primary``, ``0600``."""
    from . import paths

    paths.ensure_root()
    target = sentinel_path()
    body = json.dumps({
        "primary": primary,
        "materialized_at": time.time() if now is None else now,
    })
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(body)
    os.chmod(target, 0o600)


def is_worker() -> bool:
    """True on a runner host that serves dispatched sessions only.

    Either the env says worker, or this host carries the store sentinel (unless the
    sentinel names this host as the primary).
    """
    if daemon_role() == WORKER:
        return True
    path = sentinel_path()
    if not path.is_file():
        return False
    return not _sentinel_names_this_host(path)


def _sentinel_names_this_host(path: Path) -> bool:
    global _self_named_reported
    try:
        primary = json.loads(path.read_text()).get("primary")
    except (OSError, ValueError, AttributeError):
        return False  # empty / garbled / vanished: the sentinel's presence still counts
    if not isinstance(primary, str) or primary != socket.gethostname():
        return False
    if not _self_named_reported:
        _self_named_reported = True
        log.error("runner sentinel names this host as primary; ignoring (path=%s)", path)
    return True
