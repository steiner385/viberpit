"""Per-account claude.ai connector inventory.

Lists each Anthropic account's claude.ai connectors via ``GET /v1/mcp_servers`` with that
account's browser-login slot ACCESS token (scope ``user:mcp_servers``). Verified response
shape (docs/superpowers/specs/spikes/2026-11-29-claudeai-sync-spike.md section 4): envelope
``{data, next_page}``; entries carry ``id, display_name, url, directory_entry_id, eligible,
enterprise_managed`` among others, and NO connected/needs-auth field.

The token is a secret: it exists only in the outgoing header and is never logged, stored or
put in an exception message. :func:`inventory` never raises: a refused login is
``needs_relogin``, anything else unexpected is ``unknown``.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal

import httpx

from viberpit import account_registry
from viberpit import accounts
from server.remote_sessions.client import API_BASE, API_VERSION, REQUEST_TIMEOUT_S
from server.sessions import account_auth

log = logging.getLogger(__name__)

MCP_SERVERS_BETA = "mcp-servers-2025-12-04"
MCP_SCOPE = "user:mcp_servers"
CACHE_TTL_S = 15 * 60.0
#: Safety bound on cursor pages followed for one account.
MAX_PAGES = 20

State = Literal["ok", "needs_relogin", "unknown"]


@dataclass(frozen=True)
class Connector:
    key: str
    id: str
    display_name: str
    url: str | None
    directory_entry_id: str | None
    eligible: bool
    enterprise_managed: bool


@dataclass(frozen=True)
class AccountConnectors:
    account: str
    state: State
    connectors: tuple[Connector, ...]
    fetched_at: datetime


def normalize_url(url: str) -> str:
    """Lower-case scheme and host, strip the trailing ``/``; drop userinfo, query and fragment
    so the result is safe to use in keys, audit details and API responses."""
    parts = httpx.URL(url.strip())
    return str(parts.copy_with(scheme=parts.scheme.lower(), host=parts.host.lower(), userinfo=b"",
                               query=None, fragment=None)).rstrip("/")


def connector_key(entry: Mapping[str, Any]) -> str | None:
    """Identity of a connector across accounts: ``dir:<directory_entry_id>`` when set, else
    ``url:<normalized url>``; None when neither."""
    dir_id = entry.get("directory_entry_id")
    if isinstance(dir_id, str) and dir_id:
        return f"dir:{dir_id}"
    url = entry.get("url")
    if isinstance(url, str) and url.strip():
        try:
            return f"url:{normalize_url(url)}"
        except (httpx.InvalidURL, ValueError):
            return None
    return None


def _parse_entry(entry: Any) -> Connector | None:
    if not isinstance(entry, dict):
        return None
    key = connector_key(entry)
    cid = entry.get("id")
    if key is None or not isinstance(cid, str):
        return None
    name = entry.get("display_name")
    url = entry.get("url")
    dir_id = entry.get("directory_entry_id")
    return Connector(
        key=key, id=cid,
        display_name=name if isinstance(name, str) and name else cid,
        url=url if isinstance(url, str) and url else None,
        directory_entry_id=dir_id if isinstance(dir_id, str) and dir_id else None,
        eligible=entry.get("eligible") is True,
        enterprise_managed=entry.get("enterprise_managed") is True,
    )


def _result(account: str, state: State, connectors: tuple[Connector, ...] = ()) -> AccountConnectors:
    return AccountConnectors(account, state, connectors, datetime.now(timezone.utc))


async def fetch_account_connectors(account: str, *, client: httpx.AsyncClient) -> AccountConnectors:
    """*account*'s connectors. Never raises."""
    try:
        token = await asyncio.to_thread(account_auth.slot_access_token_for_scope, account, MCP_SCOPE)
        if token is None:
            return _result(account, "needs_relogin")
        headers = {"Authorization": f"Bearer {token}", "anthropic-version": API_VERSION,
                   "anthropic-beta": MCP_SERVERS_BETA}
        found: list[Connector] = []
        page: str | None = None
        for _ in range(MAX_PAGES):
            params = {"limit": "1000", "include_additional_installs": "true"}
            if page:
                params["page"] = page
            resp = await client.get(f"{API_BASE}/v1/mcp_servers", params=params, headers=headers)
            if resp.status_code in (401, 403):
                return _result(account, "needs_relogin")
            if not resp.is_success:
                log.warning("connector inventory for %s: HTTP %s", account, resp.status_code)
                return _result(account, "unknown")
            body = resp.json()
            if not isinstance(body, dict) or not isinstance(body.get("data"), list):
                log.warning("connector inventory for %s: unexpected response shape", account)
                return _result(account, "unknown")
            found.extend(c for c in map(_parse_entry, body["data"]) if c is not None)
            nxt = body.get("next_page")
            if not (isinstance(nxt, str) and nxt):
                return _result(account, "ok", tuple(found))
            page = nxt
        log.warning("connector inventory for %s: pagination did not terminate", account)
        return _result(account, "unknown")
    except Exception as exc:  # noqa: BLE001 — inventory must never raise
        log.warning("connector inventory for %s failed: %s", account, type(exc).__name__)
        return _result(account, "unknown")


#: Test seam: a ``httpx.MockTransport`` used instead of the network.
_transport: httpx.AsyncBaseTransport | None = None
_cache: dict[str, tuple[float, AccountConnectors]] = {}


def clear_cache() -> None:
    _cache.clear()


def anthropic_account_names() -> list[str]:
    """The sorted claude.ai (Anthropic) account names — the parity columns. Blocking."""
    return sorted(n for n, prov in accounts.all_accounts()
                  if prov == account_registry.PROVIDER_ANTHROPIC)


async def inventory(*, refresh: bool = False) -> list[AccountConnectors]:
    """Every Anthropic account's connectors, cached in memory for ``CACHE_TTL_S`` per
    account; ``refresh=True`` bypasses the cache."""
    names = anthropic_account_names()
    now = time.monotonic()
    stale = [n for n in names
             if refresh or n not in _cache or now - _cache[n][0] >= CACHE_TTL_S]
    if stale:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT_S, transport=_transport) as client:
            fetched = await asyncio.gather(*(fetch_account_connectors(n, client=client) for n in stale))
        for n, res in zip(stale, fetched):
            _cache[n] = (now, res)
    return [_cache[n][1] for n in names]
