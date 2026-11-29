"""Record of claude.ai connectors lifted into a shared MCP server (account parity).

One 0600 store file maps a connector key to the shared server it became. Holds no tokens.
Worker hosts never write shared stores, so :func:`save` refuses there."""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass

from viberpit import creds, fleet_role, paths
from server.library.names import valid_mcp_name


@dataclass(frozen=True)
class LiftRecord:
    key: str
    server_name: str
    lifted_at: str


def _path():
    return paths.store_dir() / "claudeai-lifted.json"


def load() -> dict[str, LiftRecord]:
    """Missing or malformed file (or entry) yields no record for it, never an error."""
    try:
        raw = json.loads(_path().read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, LiftRecord] = {}
    for key, rec in raw.items():
        if (isinstance(key, str) and isinstance(rec, dict)
                and isinstance(rec.get("server_name"), str) and isinstance(rec.get("lifted_at"), str)):
            out[key] = LiftRecord(key=key, server_name=rec["server_name"], lifted_at=rec["lifted_at"])
    return out


def save(records: dict[str, LiftRecord]) -> None:
    if fleet_role.is_worker():
        raise RuntimeError("worker hosts do not write the lifted-connector store")
    creds.write_json_secure(_path(), {k: asdict(r) for k, r in records.items()})


def lift_server_name(display_name: str, existing: set[str]) -> str:
    """Slug of *display_name* valid for ``valid_mcp_name``, suffixed ``-2``, ``-3`` on collision."""
    slug = re.sub(r"[^a-z0-9]+", "-", display_name.lower()).strip("-")[:56].strip("-") or "connector"
    name, n = slug, 1
    while name in existing or not valid_mcp_name(name):
        n += 1
        name = f"{slug}-{n}"
    return name
