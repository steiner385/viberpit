"""Edge side of the runner-local account store: build and scan the store view.

The primary pushes the non-secret part of its account store (manifest, config, ledger,
per-account ``.claude.json`` captures, the shared allowlist overlay, MCP client registrations)
to every worker over ``creds_sync``; :mod:`viberpit.store_view` caches and materializes it there.
This module reads it from the primary's own files and refuses to let anything secret-shaped
ride: a non-empty :func:`scan_view_for_secrets` withholds the whole view for that tick.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from viberpit import account_registry, ledger, paths
from viberpit.creds import read_json
from viberpit.store_view import VIEW_KEYS

__all__ = ["SECRET_VALUE_RE", "VIEW_KEYS", "build_store_view", "scan_view_for_secrets"]

#: A value that looks like credential material: an Anthropic key/token, a bearer header (any
#: case), or a JWT anywhere in the string (e.g. a URL query parameter).
SECRET_VALUE_RE = re.compile(r"sk-ant-|^(?i:bearer) |eyJ[A-Za-z0-9_-]{10,}\.")

# ``assert_no_secrets`` names the refused key as ``'accounts.json.<path>'``.
_REFUSED_KEY_RE = re.compile(r"refusing key 'accounts\.json\.(.+)'$")
# Files whose *keys* are ViberPit-owned and secret-free by construction (the manifest is
# already ``assert_no_secrets``-checked on every write): the key-marker rule covers them.
_KEY_SCANNED = ("manifest", "config")
# Everything else is scanned by VALUE (:data:`SECRET_VALUE_RE` over every string), because its
# keys legitimately contain the markers: Claude's ``.claude.json`` shapes carry ``maxTokens``;
# the ledger (a usage cache that holds no secret values) carries ``slotRefreshRejected``; and an
# MCP client registration -- already stripped of its secret-bearing keys by ``_redact_clients``
# -- carries ``token_endpoint_auth_method``. A key-marker scan there would withhold every real
# view.
_VALUE_SCANNED = ("ledger", "claude_json", "claude_shared", "mcp_clients")


def _read_obj(path: Path) -> dict:
    """The JSON object at *path*, or ``{}`` when the file is absent."""
    if not path.exists():
        return {}
    data = read_json(path)
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} is not a JSON object")
    return data


def build_store_view() -> dict:
    """The six VIEW_KEYS read from this (the primary's) store. Raises on an unreadable file."""
    manifest = account_registry.load_manifest().to_dict()
    accounts = manifest.get("accounts") or {}
    claude_json = {}
    for name in accounts:
        path = paths.store_claude_json_path(name)
        if path.exists():
            claude_json[name] = _read_obj(path)
    return {
        "manifest": manifest,
        "config": _read_obj(paths.config_path()),
        "ledger": ledger.read_ledger().get("accounts", {}),
        "claude_json": claude_json,
        "claude_shared": _read_obj(paths.shared_claude_json_path()),
        "mcp_clients": _redact_clients(_read_obj(paths.shared_mcp_clients_path())),
    }


def _secret_client_key(key: str) -> bool:
    return key in ("client_secret", "registration_access_token") or key.endswith(
        ("_secret", "_token"))


def _redact_clients(clients: dict) -> dict:
    """Each MCP client registration without its secret-bearing keys. A worker never starts an
    OAuth flow, so it needs the registration metadata at most — never a ``client_secret``."""
    return {issuer: ({k: v for k, v in entry.items() if not _secret_client_key(str(k))}
                     if isinstance(entry, dict) else entry)
            for issuer, entry in clients.items()}


def _secret_values(node: Any, path: str) -> list[str]:
    if isinstance(node, Mapping):
        return [hit for k, v in node.items() for hit in _secret_values(v, f"{path}.{k}")]
    if isinstance(node, (list, tuple)):
        return [hit for i, v in enumerate(node) for hit in _secret_values(v, f"{path}[{i}]")]
    if isinstance(node, str) and SECRET_VALUE_RE.search(node):
        return [path]
    return []


def scan_view_for_secrets(view: Mapping) -> list[str]:
    """Key paths in *view* that look like credential material; ``[]`` when it may ride.

    ``manifest``/``config`` get the key-marker scan (``account_registry.assert_no_secrets``);
    the ledger, MCP clients and ``.claude.json`` captures get the value scan
    (:data:`SECRET_VALUE_RE`) -- see :data:`_VALUE_SCANNED` for why. Never returns a value:
    each hit is the offending key's dotted path.
    """
    hits: list[str] = []
    for key in _KEY_SCANNED:
        try:
            account_registry.assert_no_secrets({key: view.get(key)})
        except account_registry.AccountRegistryError as exc:
            m = _REFUSED_KEY_RE.search(str(exc))
            hits.append(m.group(1) if m else str(exc))
    for key in _VALUE_SCANNED:
        hits += _secret_values(view.get(key), key)
    return hits
