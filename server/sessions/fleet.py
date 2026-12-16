"""Host ranking for multi-host session dispatch.

Pure functions only — no DB, no network — so dispatch policy is unit-testable
without two live hosts (spec: "Dispatch logic must be unit testable without two
live hosts").

Repo locality is deliberately **not** an input. ``ensure_clone``
(``src/viberpit/gitrepos.py``) is lazy and idempotent, so a cold host clones on
demand; filtering on locality would strand nearly every session on dobby and
defeat the offload goal (spec open question 1, resolved 2026-08-21).

Host choice and account choice are independent: spec decision 5 removed
account-to-host affinity, so ``select_account`` runs unchanged and this ranks
hosts as a separate, composable step.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping

from viberpit.engines import AgentEngine
from server.sessions.host_engines import (
    EngineAvailability,
    LEGACY_ENGINES,
    engine_dispatchable,
)
from server.sessions.host_platforms import LINUX_ONLY, platform_dispatchable

# Free memory at or above this is "plenty" — more does not score higher.
_MEM_SATURATION_MB = 4096
# Free session slots at or above this are "plenty". Headroom is a slot COUNT, not the
# free fraction: as a fraction a 12-slot host with 11 free tied a 6-slot host with 5
# free, so a host was penalised for having a big cap (2026-12-16 placement report).
_HEADROOM_SATURATION_SLOTS = 6
# Score weights; they sum to 1.0 so a host's base score is bounded by its weight.
_W_HEADROOM, _W_MEM, _W_LOAD = 0.5, 0.3, 0.2
# Used when a probe returned no value for a metric. Deliberately mid-range: an
# unmeasured host should neither win outright nor be effectively excluded.
_UNKNOWN_METRIC = 0.5

__all__ = ["HostCandidate", "rank_hosts", "score_host", "engine_rejection",
           "platform_rejection"]


@dataclass(frozen=True)
class HostCandidate:
    """A snapshot of one host's dispatchability, built from a ``Host`` row."""

    name: str
    enabled: bool
    healthy: bool | None
    weight: int
    active_sessions: int
    max_sessions: int | None
    load_avg: float | None
    mem_available_mb: int | None
    #: CPUs the runner's daemon may run on (``/info.cpuCount``). ``load_avg`` is the raw
    #: 1-minute run queue, so it is divided by this before scoring; None (a runner that
    #: predates the field) scores the raw value, exactly as before.
    cpu_count: int | None = None
    #: What this runner last advertised it can run. Defaults to the Claude-only
    #: compatibility map so every existing construction site — and every legacy
    #: runner — keeps its current meaning without restating it.
    engines: Mapping[AgentEngine, EngineAvailability] = field(
        default_factory=lambda: dict(LEGACY_ENGINES))
    #: Host platforms this runner advertises; Linux-only until it says otherwise.
    platforms: frozenset[str] = LINUX_ONLY


def engine_rejection(
    c: HostCandidate,
    engine: AgentEngine,
    *,
    expected_contract_sha256: str | None = None,
) -> str | None:
    """Why *c* cannot run *engine*, or None when it can.

    A thin, named wrapper over the one verdict function so callers that must
    EXPLAIN the exclusion (the dispatch error, the fleet page) and the ranker that
    merely applies it read the same answer.
    """
    ok, reason = engine_dispatchable(
        c.engines, engine, expected_contract_sha256=expected_contract_sha256)
    return None if ok else (reason or "unavailable")


def platform_rejection(c: HostCandidate, platform: str | None) -> str | None:
    """Why *c* cannot serve work needing *platform*, or None when it can."""
    if platform_dispatchable(c.platforms, platform):
        return None
    return f"platform {platform} not advertised"


def _dispatchable(c: HostCandidate, *, ignore_capacity: bool = False) -> bool:
    """True iff *c* may receive a new session right now.

    ``healthy is None`` (never probed) is NOT dispatchable. Treating unknown as
    up is how you dispatch into a host that has been down since boot.

    ``ignore_capacity`` drops the slot-count leg ONLY, for a session that does
    not occupy a slot — see ``rank_hosts``.
    """
    if not c.enabled or c.healthy is not True:
        return False
    if (not ignore_capacity
            and c.max_sessions is not None and c.active_sessions >= c.max_sessions):
        return False
    return True


def score_host(c: HostCandidate) -> float:
    """Higher is better. Only meaningful for dispatchable candidates."""
    if c.max_sessions:
        free = max(0, c.max_sessions - c.active_sessions)
        headroom = min(1.0, free / _HEADROOM_SATURATION_SLOTS)
    else:
        headroom = 1.0

    mem = (_UNKNOWN_METRIC if c.mem_available_mb is None
           else min(1.0, c.mem_available_mb / _MEM_SATURATION_MB))

    if c.load_avg is None:
        load = _UNKNOWN_METRIC
    else:
        per_core = max(0.0, c.load_avg) / (c.cpu_count if c.cpu_count and c.cpu_count > 0 else 1)
        load = 1.0 / (1.0 + per_core)

    return c.weight * (_W_HEADROOM * headroom + _W_MEM * mem + _W_LOAD * load)


def rank_hosts(
    candidates: list[HostCandidate],
    *,
    engine: AgentEngine | None = None,
    platform: str | None = None,
    expected_contract_sha256: str | None = None,
    ignore_capacity: bool = False,
) -> list[str]:
    """Return dispatchable host names, best first.

    Ties break by name so dispatch is deterministic and reproducible in tests.

    ``engine`` filters BEFORE scoring, not after: a host that cannot run the
    requested engine is not a lower-ranked candidate, it is not a candidate. The
    default (None) preserves the pre-engine behavior for every existing caller.

    ``platform`` filters the same way: a host that does not advertise it (e.g.
    ``windows``) is not a candidate for work that needs it.

    ``ignore_capacity`` admits a host that is merely FULL, for a session that
    consumes no capacity slot. Today that is exactly the assistant, which the
    daemon's global-cap gate and ``_consumes_capacity_slot`` already exempt — and
    which ``owned_active_session_count`` (the number ``active_sessions`` mirrors)
    therefore never counts. Ranking it against a cap it is not in was how a
    slotless session got refused *for lack of a slot*, leaving the drawer
    unopenable whenever the primary was full (#2184).

    It relaxes that one leg and no other. ``enabled``/``healthy``/engine
    compatibility still apply: refusing an assistant launch when every daemon is
    down or skew-fenced is correct, and the caller turns it into a typed 409.
    Scoring is unchanged — an over-cap host simply scores zero headroom and ranks
    last, so it is a fallback, not a preference.
    """
    usable = [c for c in candidates if _dispatchable(c, ignore_capacity=ignore_capacity)]
    if engine is not None:
        usable = [
            c for c in usable
            if engine_rejection(
                c, engine, expected_contract_sha256=expected_contract_sha256) is None
        ]
    if platform is not None:
        usable = [c for c in usable if platform_rejection(c, platform) is None]
    usable.sort(key=lambda c: (-score_host(c), c.name))
    return [c.name for c in usable]
