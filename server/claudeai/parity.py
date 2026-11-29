"""Per-account parity matrix: which connectors, skills and agents each account has.

:func:`build_parity` is pure; the route gathers its inputs. Rows carry keys and labels only,
never tokens or URLs."""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from viberpit import paths
from server.claudeai.connectors import AccountConnectors, Connector
from server.claudeai.lifted import LiftRecord

CellState = Literal["present", "missing", "not_eligible", "needs_relogin", "unknown", "private_copy"]


@dataclass
class ParityRow:
    kind: Literal["connector", "skill", "agent"]
    key: str
    label: str
    identity: Literal["shared", "per_account", "lifted_pending"]
    cells: dict[str, CellState]
    #: Only for ``lifted_pending``: the shared server awaiting sign-in.
    server_name: str | None = None


def shared_agent_names() -> list[str]:
    """Agent names in the shared base (``agents/*.md`` stems)."""
    root = paths.shared_base() / "agents"
    if not root.is_dir():
        return []
    return sorted(p.stem for p in root.glob("*.md") if p.is_file())


def _connector_rows(inv: Iterable[AccountConnectors], lifted: Mapping[str, LiftRecord],
                    authed_servers: set[str], accounts: Sequence[str]) -> list[ParityRow]:
    by_account = {a.account: a for a in inv}
    held: dict[str, dict[str, Connector]] = {
        name: {c.key: c for c in a.connectors} for name, a in by_account.items() if a.state == "ok"}
    keys = sorted({k for per in held.values() for k in per})
    rows: list[ParityRow] = []
    for key in keys:
        label_src = next((held[a][key] for a in accounts if key in held.get(a, {})),
                         next(h[key] for h in held.values() if key in h))
        record = lifted.get(key)
        if record is not None and record.server_name in authed_servers:
            rows.append(ParityRow("connector", key, label_src.display_name, "shared",
                                  {a: "present" for a in accounts}))
            continue
        pending = record is not None
        cells: dict[str, CellState] = {}
        for a in accounts:
            state = by_account[a].state if a in by_account else "unknown"
            if state != "ok":
                cells[a] = state  # type: ignore[assignment]
            elif key in held[a]:
                cells[a] = "present" if held[a][key].eligible else "not_eligible"
            else:
                cells[a] = "missing"
        rows.append(ParityRow("connector", key, label_src.display_name,
                              "lifted_pending" if pending else "per_account", cells,
                              record.server_name if record is not None else None))
    return rows


def build_parity(inv: list[AccountConnectors], lifted: dict[str, LiftRecord], authed_servers: set[str],
                 private_dirs: dict[str, set[str]], accounts: list[str], *,
                 skills: Sequence[str] = (), agents: Sequence[str] = ()) -> list[ParityRow]:
    rows = _connector_rows(inv, lifted, authed_servers, accounts)
    for kind, dirname, names in (("skill", "skills", skills), ("agent", "agents", agents)):
        for name in names:
            rows.append(ParityRow(kind, name, name, "shared",  # type: ignore[arg-type]
                                  {a: "private_copy" if dirname in private_dirs.get(a, set()) else "present"
                                   for a in accounts}))
    return rows
