"""The runner's half of MCP grant distribution (#3287; spec 2026-11-04 §3 runners, §6 runner
capture).

The edge pushes the shared MCP store's public view beside the Claude envelopes on every
``creds_sync``; :mod:`server.ipc.creds_rpc` lands it in :func:`viberpit.mcp_view_store.runner_view`
and then calls :func:`sync_local_dirs` here. This module decides whether the runner may write
its own account dirs at all and, when it may, publishes the view into each of them the way the
edge does for its own tree (``creds.sync_cfg_mcp_oauth``, which on a worker reads the pushed view)
and returns the dirs' refresh-token-bearing bundles — terminal ``claude mcp login``s made on this
host — as the ``mcp_offers`` the edge merges under its store lock.

Designer call 1: while the runner's account tree is still the sshfs mount of the edge's
``~/.claude-accounts`` the runner only caches the view. The edge's own publish already covers a
shared tree, and two writers of one dir over a network mount is the race this phase exists to
retire. :func:`owns_account_dirs` therefore requires ``cfg_root()`` to be *provably* local
(:func:`server.obs.logdir.is_shared_dir` fails closed on an unreadable mount table).

The same "provably local" test gates the runner-local account store: :func:`materialize_store_view`
(the creds_sync handler and the daemon boot both call it) writes the cached primary store view
into ``root()`` only when :func:`root_is_local`. A worker that still mounts the primary's store
caches the view and writes nothing — materializing there would rewrite the PRIMARY's
``accounts.json``/``ledger.json`` and plant ``.runner-view`` on it.

Everything here blocks on dir and mount-table IO; the RPC handler threads it (#2852).
"""
from __future__ import annotations

import logging
from collections.abc import Iterable

from server.fsmounts import Mounts
from server.obs.logdir import is_shared_dir
from viberpit import creds, fleet_role, paths
from viberpit.configdir import CREDENTIALS_NAME
from viberpit.mcp_view_store import runner_view

log = logging.getLogger(__name__)


def owns_account_dirs(*, mounts: Mounts | None = None) -> bool:
    """True when this daemon may write MCP views into its account dirs: a worker whose
    ``cfg_root()`` is provably on a host-local filesystem."""
    return fleet_role.is_worker() and not is_shared_dir(paths.cfg_root(), mounts=mounts)


def root_is_local(*, mounts: Mounts | None = None) -> bool:
    """True when ``paths.root()`` is provably on a host-local filesystem (fails closed)."""
    return not is_shared_dir(paths.root(), mounts=mounts)


# The digest last reported as "cached, not materialized", so the INFO fires once per change.
_shared_noted: str | None = None


def materialize_store_view(*, mounts: Mounts | None = None) -> list[str]:
    """Write the cached runner store view into ``root()``; return the files written.

    ``[]`` without writing when no view is held or when ``root()`` is not provably local
    (still the sshfs mount of the primary's store, or an unreadable mount table): then the
    view stays cached only, logged at INFO once per digest. The pending ledger journal is
    replayed over the pushed ledger. Callers decide the role (worker only)."""
    global _shared_noted
    from viberpit.ledger_journal import runner_journal
    from viberpit.store_view import runner_store_view

    store = runner_store_view()
    held = store.held_digest()
    if held is None:
        return []
    if not root_is_local(mounts=mounts):
        if _shared_noted != held:
            _shared_noted = held
            log.info("runner store view cached; root is shared, not materializing")
        return []
    _shared_noted = None
    return store.materialize(replay=runner_journal().replay)


def sync_local_dirs(*, mounts: Mounts | None = None, changed_keys: Iterable[str] = ()) -> dict:
    """Publish the pushed view into every local account dir; return the dirs' offers.

    ``{}`` without touching the filesystem (beyond the mount table) when the view has never
    synced or :func:`owns_account_dirs` is False. Otherwise, for every child dir of
    ``cfg_root()`` holding ``CREDENTIALS_NAME``: its offers under :func:`creds.offerable_mcp`
    are read *before* the publish, folded with :func:`creds.merge_mcp_bundles`, then
    :func:`creds.sync_cfg_mcp_oauth` lands the view — minus the keys the dir is still ahead of
    (:func:`creds.publishable_store`), so a login is stripped only once a pushed view holds it. A dir that fails is skipped (DEBUG with traceback) so one torn file never holds the
    others back. For every server named by ``changed_keys`` (bundles that arrived, changed or were
    dropped) its ``mcp-needs-auth-cache.json`` entry is cleared in the local dirs, as the edge does
    after a login in its own tree. Never logs token values: counts only."""
    view = runner_view()
    store = view.bundles()
    if store is None or not owns_account_dirs(mounts=mounts):
        return {}
    drop = creds.pushed_drop_keys()
    offers: dict = {}
    written = 0
    root = paths.cfg_root()
    for cfg_dir in sorted(root.iterdir()) if root.is_dir() else []:
        cred = cfg_dir / CREDENTIALS_NAME
        if not (cfg_dir.is_dir() and cred.is_file()):
            continue
        try:
            dir_mcp = creds.read_json(cred).get("mcpOAuth")
            dir_mcp = dir_mcp if isinstance(dir_mcp, dict) else {}
            offers = creds.merge_mcp_bundles(offers, creds.offerable_mcp(dir_mcp, store, drop=drop))
            # The publish leaves a dir copy the view has not caught up with alone
            # (creds.publishable_store), so a login is stripped only once the edge holds it.
            if creds.sync_cfg_mcp_oauth(cfg_dir, drop=drop):
                written += 1
        except Exception:
            log.debug("runner mcp view: skipping account dir %s", cfg_dir.name, exc_info=True)
    if changed_keys:
        from server.mcp_auth import clear_needs_auth_cache, short_name

        servers = sorted({short_name(k) for k in changed_keys})
        cleared: set[str] = set()
        for server in servers:
            try:
                cleared.update(clear_needs_auth_cache(server))
            except Exception:
                log.debug("runner mcp view: needs-auth clear failed server=%s", server, exc_info=True)
        if cleared:
            log.info("runner mcp view cleared needs-auth cache servers=%s dirs=%d", servers, len(cleared))
    if written or offers:
        log.info("runner mcp view published dirs=%d offered=%d", written, len(offers))
    return offers
