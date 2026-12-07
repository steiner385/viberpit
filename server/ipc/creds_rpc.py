"""Daemon RPC for the Claude credential broker (#2629, spec §2) and MCP distribution (#3287).

The edge pushes the primary's envelopes to every runner over the RPC channel it already holds;
the daemon hands them to the process-wide :class:`EnvelopeStore` (memory + host-local ``0600``
cache) and acks the highest generation it holds per account.

The same push optionally carries the shared MCP store's public view (``mcp_bundles``) and the
grant reconcile's live purge keys (``mcp_drop``); the daemon caches them in the process-wide
:class:`McpViewStore` and, when it owns its account dirs (:mod:`server.ipc.runner_mcp`),
publishes the view into them and answers with the dirs' terminal logins as ``mcp_offers``. An
old edge sends neither field and gets exactly ``{"acks": ...}`` back; a new edge gets
``mcp_offers`` only when there is something to offer.

Remote Control (runner follow-up to plan 2026-11-24): the push may also carry ``rc_envelopes``,
each Remote-Control-ready account's claude.ai access token + org UUID. They go to their own
:func:`~viberpit.credential_envelope.rc_runner_store` (same lease, own generations and
``0600`` cache); an absent field — an edge that vends none, or an old edge — drops what was
held, so new Remote Control launches fail closed. A malformed entry is skipped, never failing
the sync. The daemon answers ``rc_acks`` when it holds any, then tells the orchestrator
(``remote_control_credentials_synced``) so live Remote Control sessions get the new token.

Runner-local account store: the push may carry ``store_view`` (the primary's non-secret store
view, sent only when the digest the runner last answered differs) with ``primary`` (the edge's
hostname), ``store_digest`` (the edge's current view digest, every tick) and
``ledger_acked_seq`` (the highest ledger-journal seq the primary has applied). A worker first
drops the journal records the edge acked, then caches the view in
:func:`~viberpit.store_view.runner_store_view` and — only when ``root()`` is provably host-local
(:func:`server.ipc.runner_mcp.materialize_store_view`) — materializes it into ``root()`` with the
still-unacked records replayed on top, before the MCP block, so ``runner_mcp.sync_local_dirs``
sees the local tree. A tick without the view but with a matching ``store_digest`` renews the view
lease; a lapsed lease is a throttled WARNING, never a refused launch. A malformed view (or a
journal/disk fault) is a throttled WARNING that skips that part, never the acks; a non-worker
host ignores the view. After the MCP block it answers ``store_digest`` (the view it holds) and
``ledger_deltas`` (its pending journal records), each only when there is one: a worker that
never received a view answers an old edge with exactly ``{"acks": ...}``.
"""
from __future__ import annotations

import asyncio
import functools
import logging
import time

from fastapi import FastAPI

from server.ipc import runner_mcp
from server.ipc.daemon import register_rpc
from server.obs.logdedupe import LogThrottle, log_throttled
from viberpit import credential_envelope, fleet_role
from viberpit.ledger_journal import runner_journal
from viberpit.mcp_view_store import runner_view
from viberpit.store_view import VIEW_WARN_WINDOW_S, runner_store_view

log = logging.getLogger(__name__)
# Standing store-view conditions (rejected, not materialized, stale, not a worker) recur on
# every push tick: WARN once per window per condition, not every 30 s.
_view_log = LogThrottle(window_s=VIEW_WARN_WINDOW_S)


def _rc_envelopes(raw: object) -> list[credential_envelope.Envelope]:
    """The well-formed Remote Control envelopes in *raw*: ``oauth_access`` with an org UUID.
    Anything else is skipped (logged by account only, never the token)."""
    out: list[credential_envelope.Envelope] = []
    for item in raw if isinstance(raw, list) else []:
        try:
            env = credential_envelope.Envelope.from_dict(item)
        except (KeyError, TypeError, ValueError, AttributeError):
            log.info("creds_sync: skipped a malformed remote control envelope")
            continue
        if env.kind != credential_envelope.OAUTH_ACCESS or not env.org_uuid:
            log.info("creds_sync: skipped a remote control envelope for %s (kind=%s, org=%s)",
                     env.account, env.kind, bool(env.org_uuid))
            continue
        out.append(env)
    return out


def _take_store_view(p: dict, lease_s: float) -> None:
    """Drop the journal records the edge acked, then cache + materialize a pushed store view
    with the still-unacked records replayed on top. The ack comes first: a record the primary
    has already applied must not be replayed over the (newer) value the view carries.
    Blocking file IO: the handler runs it in a thread. Never raises — the envelope acks are
    already taken."""
    acked = p.get("ledger_acked_seq")
    if isinstance(acked, int) and not isinstance(acked, bool):
        try:
            runner_journal().ack(acked)
        except Exception:  # noqa: BLE001 — a journal fault must not fail the sync
            log.warning("creds_sync: ledger journal ack failed", exc_info=True)
    view = p.get("store_view")
    if not isinstance(view, dict):
        _renew_store_view(p.get("store_digest"), lease_s)
        return
    if not fleet_role.is_worker():
        log_throttled(log, _view_log, "not-worker", logging.WARNING,
                      "creds_sync: store view ignored; this host is not a worker")
        return
    try:
        runner_store_view().sync(view, lease_s, primary=str(p.get("primary") or ""))
        files = runner_mcp.materialize_store_view()
    except ValueError as exc:  # the message names the key path, never a value
        log_throttled(log, _view_log, "rejected", logging.WARNING,
                      "creds_sync: store view rejected: %s", exc)
    except Exception:  # noqa: BLE001 — a full/readonly disk must not cost the envelope acks
        log_throttled(log, _view_log, "not-materialized", logging.WARNING,
                      "creds_sync: store view not materialized", exc_info=True)
    else:
        if files:
            log.info("runner store view materialized files=%d", len(files))


def _renew_store_view(digest: object, lease_s: float) -> None:
    """A tick without the full view: renew the view lease when the edge's ``store_digest``
    equals the held one, then report a lapsed lease (throttled WARNING). Launches continue
    from the cached manifest either way — an edge withholding the view is not an outage."""
    if not fleet_role.is_worker():
        return
    store = runner_store_view()
    if isinstance(digest, str) and len(digest) == 64:
        try:
            store.renew(digest, lease_s)
        except Exception:  # noqa: BLE001 — a full disk must not cost the envelope acks
            log_throttled(log, _view_log, "renew", logging.WARNING,
                          "creds_sync: store view lease not renewed", exc_info=True)
    synced = store.synced_at()
    if synced is not None and store.is_stale():
        log_throttled(log, _view_log, "stale", logging.WARNING,
                      "runner store view stale age_s=%.0f; launches continue from the "
                      "cached manifest", max(0.0, time.time() - synced))


def _store_answer() -> dict:
    """``store_digest`` / ``ledger_deltas`` for the reply, each only when there is one.
    Never raises: a journal that cannot be read costs the reply its deltas only."""
    out: dict = {}
    held = runner_store_view().held_digest()
    if held is not None:
        out["store_digest"] = held
    try:
        pending = runner_journal().pending()
    except Exception:  # noqa: BLE001 — a journal fault must not fail the sync
        log.warning("creds_sync: ledger journal unreadable; no ledger_deltas", exc_info=True)
        pending = []
    if pending:
        out["ledger_deltas"] = pending
    return out


def register_creds(app: FastAPI) -> None:
    async def creds_sync(p: dict) -> dict:
        envelopes = [credential_envelope.Envelope.from_dict(e) for e in p.get("envelopes", [])]
        lease_s = float(p["lease_s"])
        acks = credential_envelope.runner_store().sync(envelopes, lease_s)
        res: dict = {"acks": acks}
        rc_acks = credential_envelope.rc_runner_store().sync(
            _rc_envelopes(p.get("rc_envelopes")), lease_s)
        if rc_acks:
            res["rc_acks"] = rc_acks
        orchestrator = getattr(app.state, "orchestrator", None)
        synced = getattr(orchestrator, "remote_control_credentials_synced", None)
        if callable(synced):
            synced()
        await asyncio.to_thread(_take_store_view, p, lease_s)
        bundles = p.get("mcp_bundles")
        if isinstance(bundles, dict):
            # A malformed ``mcp_drop`` (a bool, a bare string) must not fail the sync after
            # the envelope acks were taken; anything but a list is treated as no purge keys.
            drop = p.get("mcp_drop")
            changed = await asyncio.to_thread(
                runner_view().sync, bundles, drop if isinstance(drop, list) else [])
            offers = await asyncio.to_thread(
                functools.partial(runner_mcp.sync_local_dirs, changed_keys=changed))
            if offers:
                res["mcp_offers"] = offers
        res.update(await asyncio.to_thread(_store_answer))
        return res

    register_rpc(app, "creds_sync", creds_sync)
