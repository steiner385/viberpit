"""Route a session to a host's orchestrator.

Holds a map of host name -> RemoteOrchestrator. Every entry is a REMOTE
orchestrator talking to a daemon; this module must never construct an in-process
SessionOrchestrator. When no host is reachable the correct outcome is
NoHostAvailable, not a local fallback that would run a second orchestrator over
the shared database (the 2026-06-23 "Ready while working" incident, and N hosts
multiply the opportunities for it).
"""
from __future__ import annotations

import logging

from sqlalchemy import func, select as sa_select

from viberpit.engines import AgentEngine
from server.db import db_session
from server.db.models import Host
from server.sessions.fleet import HostCandidate, engine_rejection, platform_rejection, rank_hosts
from server.sessions.host_engines import parse_engines_info
from server.sessions.host_platforms import parse_platforms_info

log = logging.getLogger(__name__)

# Fallback name for hosts seeded from a unix-socket endpoint (they really are local).
# HTTPS-endpoint seeds derive their name from the hostname instead.
DEFAULT_HOST_NAME = "local"

__all__ = ["FleetRouter", "UnknownHost", "NoHostAvailable", "NoEngineHostAvailable",
           "PinnedHostUnavailable", "ensure_default_host", "DEFAULT_HOST_NAME"]


class UnknownHost(Exception):
    """Raised when a caller names a host the router does not hold."""


class NoHostAvailable(Exception):
    """Raised when no host is enabled, healthy and under capacity."""


class NoEngineHostAvailable(NoHostAvailable):
    """No otherwise-dispatchable host advertises the requested engine.

    A subclass, not a sibling: every existing ``except NoHostAvailable`` still
    catches it, but a caller that wants to say *why* (the API's 503 body, the
    launch UI's inline error) can name the engine and the per-host reasons instead
    of "no host available", which sends an operator looking at host health when the
    real answer is "install the Codex binary".
    """

    def __init__(self, engine: AgentEngine, reasons: dict[str, str]) -> None:
        self.engine = engine
        self.reasons = dict(reasons)
        detail = ", ".join(f"{host}: {why}" for host, why in sorted(reasons.items()))
        super().__init__(
            f"no healthy host can run engine {engine.value}"
            + (f" ({detail})" if detail else ""))


class PinnedHostUnavailable(NoHostAvailable):
    """A strictly pinned host exists but cannot take the session right now.

    A subclass so every ``except NoHostAvailable`` still catches it, but it carries
    the pinned host, why it was refused (disabled, unhealthy, at its cap, missing
    the engine) and the hosts that COULD take the session, so the caller can pick
    one instead of being moved to it silently.
    """

    def __init__(self, host: str, reason: str, valid_hosts: list[str]) -> None:
        self.host = host
        self.reason = reason
        self.valid_hosts = list(valid_hosts)
        super().__init__(
            f"host {host!r} {reason}; a pinned session is never placed on another host "
            f"or queued. Hosts that can take it now: {_host_list(valid_hosts)}")


def _host_list(names: list[str]) -> str:
    return ", ".join(names) if names else "none"


def _pin_refusal(c: HostCandidate | None, *, engine: AgentEngine | None,
                 platform: str | None, expected_contract_sha256: str | None) -> str:
    """Why the candidate *c* is not in ``rank_hosts``' answer, in the order the ranker
    applies its legs. A missing registry row leads: the router holds a client for the
    host, but the ranker has nothing to rank it on."""
    if c is None:
        return "has no fleet registry row"
    if not c.enabled:
        return "is disabled"
    if c.healthy is not True:
        return "is unhealthy" if c.healthy is False else "has not passed a health probe yet"
    if engine is not None and (why := engine_rejection(
            c, engine, expected_contract_sha256=expected_contract_sha256)) is not None:
        return f"cannot run engine {engine.value} ({why})"
    if platform is not None and (why := platform_rejection(c, platform)) is not None:
        return f"cannot serve this session ({why})"
    if c.max_sessions is not None and c.active_sessions >= c.max_sessions:
        return f"is at its session cap ({c.active_sessions}/{c.max_sessions})"
    return "is not dispatchable"


class FleetRouter:
    """Owns one remote orchestrator per fleet host."""

    def __init__(self) -> None:
        self._orchs: dict[str, object] = {}

    def add(self, name: str, orch: object) -> None:
        self._orchs[name] = orch

    def names(self) -> list[str]:
        return sorted(self._orchs)

    def get(self, name: str):
        try:
            return self._orchs[name]
        except KeyError:
            raise UnknownHost(
                f"no orchestrator for host {name!r}; known hosts: {self.names()}"
            ) from None

    async def reachable_names(self, *, always: str | None = None) -> list[str]:
        """Hosts worth fanning out an aggregate read to right now.

        Every no-id fan-out (``list_sessions``, the ``_make_merge_all`` family, the
        codex account reads) asks EVERY host and waits for the slowest. A POWERED-OFF
        host does not refuse the connection, it black-holes it, so each call pays the
        full connect timeout plus its retry — 13.04s per request, measured 2026-09-09,
        on an endpoint the UI polls every 5s, for the 17 hours rocky was down. The
        registry knew the whole time (healthy=False, "DaemonTimeout"); the fan-out
        simply never asked. ``_dispatchable`` reads exactly this state for dispatch.

        The predicate is REACHABLE, not healthy, and the difference is load-bearing: a
        host fenced by version skew or a protocol mismatch is undispatchable but answers
        fine, and it is running live sessions — dropping it would trade a slow dashboard
        for a wrong one. ``FENCED_REACHABLE_PREFIXES`` (host_probe) already draws that
        line for the deploy targeter; this reads it back rather than restating it.

        ``always`` is never dropped — the primary, whose failure is contractually a
        raise rather than a silent partial result.

        Fails OPEN: an unreadable registry returns every host, because slow beats blank.
        Bounded staleness is the accepted cost — a host that recovers is skipped until
        the next 30s probe, and its sessions come from the primary's mirror meanwhile,
        exactly as they do today while it is timing out.
        """
        from server.sessions.host_probe import FENCED_REACHABLE_PREFIXES

        names = set(self._orchs)
        try:
            async with db_session() as db:
                rows = (await db.execute(sa_select(Host))).scalars().all()
        except Exception:
            log.warning("fleet: registry unreadable — fanning out to every host",
                        exc_info=True)
            return sorted(names)

        skip = set()
        for r in rows:
            if r.name not in names or r.name == always:
                continue
            # healthy True (up) and None (never probed) both mean "ask it". Only an
            # observed failure justifies skipping, and only a non-fenced one.
            if r.healthy is not False:
                continue
            if (r.last_error or "").startswith(FENCED_REACHABLE_PREFIXES):
                continue
            skip.add(r.name)
        if skip:
            log.debug("fleet: skipping unreachable hosts for this fan-out: %s",
                      sorted(skip))
        return sorted(names - skip)

    async def candidates(self) -> list[HostCandidate]:
        """Build ranking inputs from the registry, limited to hosts we can reach.

        A registry row we hold no client for is not dispatchable — it would rank
        fine and then fail at call time.
        """
        async with db_session() as db:
            rows = (await db.execute(sa_select(Host))).scalars().all()
        return [
            HostCandidate(
                name=r.name,
                enabled=r.enabled,
                healthy=r.healthy,
                weight=r.weight,
                active_sessions=r.active_sessions or 0,
                max_sessions=r.max_sessions,
                load_avg=r.load_avg,
                cpu_count=r.cpu_count,
                mem_available_mb=r.mem_available_mb,
                engines=parse_engines_info(r.engines),
                platforms=parse_platforms_info(r.platforms),
            )
            for r in rows
            if r.name in self._orchs
        ]

    async def pick(
        self,
        *,
        prefer: str | None = None,
        engine: AgentEngine | None = None,
        platform: str | None = None,
        expected_contract_sha256: str | None = None,
        ignore_capacity: bool = False,
        strict: bool = False,
    ) -> list[str]:
        """Return hosts to try, best first.

        *prefer* moves an explicitly chosen host to the front but does not drop
        the others: a manual choice should still fail over rather than fail. It is
        a preference, never permission — a preferred host that cannot run *engine*
        is filtered out with the rest rather than promoted into a dispatch that
        would fail at the daemon. The same holds for *platform*.

        *strict* makes *prefer* a pin: the answer is ``[prefer]`` alone, or a
        refusal naming why and which hosts could take the session instead —
        ``UnknownHost`` for a name the router does not hold, ``PinnedHostUnavailable``
        for a disabled, unhealthy, full or engine/platform-incompatible one.

        *ignore_capacity* is for a session that occupies no slot (the assistant);
        see ``rank_hosts``. Every other refusal leg still applies, and still
        arrives here as NoHostAvailable.
        """
        if strict and not prefer:
            raise ValueError("strict placement needs a host to pin to")
        if prefer and prefer not in self._orchs and not strict:
            raise UnknownHost(
                f"no orchestrator for host {prefer!r}; known hosts: {self.names()}")
        candidates = await self.candidates()
        order = rank_hosts(
            candidates, engine=engine, platform=platform,
            expected_contract_sha256=expected_contract_sha256, ignore_capacity=ignore_capacity)
        if strict:
            if prefer in order:
                return [prefer]
            if prefer not in self._orchs:
                raise UnknownHost(
                    f"unknown host {prefer!r}; fleet hosts: {_host_list(self.names())}; "
                    f"hosts that can take it now: {_host_list(order)}")
            reason = _pin_refusal(
                next((c for c in candidates if c.name == prefer), None),
                engine=engine, platform=platform,
                expected_contract_sha256=expected_contract_sha256)
            raise PinnedHostUnavailable(prefer, reason, order)
        if prefer and prefer in order:
            order = [prefer] + [h for h in order if h != prefer]
        elif prefer:
            log.info("fleet: preferred host %r is not a candidate for engine %s, platform %s",
                     prefer, engine.value if engine else "any", platform or "any")
        if not order:
            if engine is not None:
                # Distinguish "your fleet is down" from "your fleet cannot run this
                # engine". Only hosts that WOULD have been dispatchable can be
                # excluded *for the engine*; an unhealthy host is a health problem,
                # and reporting it as "codex not advertised" would send an operator
                # to install a binary on a box that is simply unreachable.
                healthy = set(rank_hosts(candidates, ignore_capacity=ignore_capacity))
                incompatible = {
                    c.name: why
                    for c in candidates
                    if c.name in healthy
                    and (why := engine_rejection(
                        c, engine,
                        expected_contract_sha256=expected_contract_sha256)) is not None
                }
                if incompatible:
                    raise NoEngineHostAvailable(engine, incompatible)
            if platform is not None:
                healthy = set(rank_hosts(candidates, ignore_capacity=ignore_capacity))
                lacking = {c.name: why for c in candidates if c.name in healthy
                           and (why := platform_rejection(c, platform)) is not None}
                if lacking:
                    detail = ", ".join(f"{h}: {w}" for h, w in sorted(lacking.items()))
                    raise NoHostAvailable(
                        f"no healthy host advertises platform {platform} ({detail})")
                raise NoHostAvailable(
                    f"no enabled, healthy host with capacity for platform {platform}")
            raise NoHostAvailable(
                "no enabled, healthy host with capacity; refusing to run in-process "
                "to avoid a split-brain over the shared database")
        return order


def _derive_host_name(endpoint_str: str) -> str:
    """Derive a short display name from a daemon endpoint string.

    HTTPS endpoints use the first label of their hostname:
      https://rocky.tail0dd570.ts.net:9443  →  rocky
    Unix sockets stay DEFAULT_HOST_NAME ('local') — they really are local.
    """
    try:
        from server.ipc.paths import parse_endpoint
        ep = parse_endpoint(endpoint_str)
        if ep.is_tcp and ep.host:
            return ep.host.split(".")[0]
    except Exception:
        pass
    return DEFAULT_HOST_NAME


async def ensure_default_host(endpoint: str) -> str | None:
    """Resolve which registry host *endpoint* is, seeding a one-row fleet if empty.

    Returns the host name, or None when the registry is operator-managed and does
    not contain this endpoint — in that case we genuinely do not know which host
    we are talking to, and a wrong host stamp is worse than an absent one.

    Seeding no-ops when ANY host already exists: once an operator manages the
    registry, startup must not inject rows behind their back.
    """
    from server.ipc.paths import parse_endpoint

    async with db_session() as db:
        # Already registered — return its name, renaming 'local' → derived if needed.
        row = (await db.execute(
            sa_select(Host).where(Host.endpoint == endpoint))).scalars().first()
        if row is not None:
            if row.name == DEFAULT_HOST_NAME:
                derived = _derive_host_name(endpoint)
                if derived != DEFAULT_HOST_NAME:
                    log.info("fleet: renaming auto-seeded host %r -> %r",
                             row.name, derived)
                    row.name = derived
                    return derived
            return row.name

        # Repair the AUTO-SEEDED row when its endpoint cannot be parsed. #720
        # seeded it with str(endpoint) before Endpoint had a __str__, storing the
        # dataclass repr, and nothing could fix it afterwards: this function
        # no-ops once any host exists and the API refuses to set endpoint.
        # Scoped deliberately — only our own row, only when unusable, so an
        # operator's deliberate endpoint is never rewritten behind their back.
        # Also renames the row when the endpoint resolves to a non-local host. #743
        seeded = (await db.execute(
            sa_select(Host).where(Host.name == DEFAULT_HOST_NAME))).scalars().first()
        if seeded is not None:
            try:
                parse_endpoint(seeded.endpoint)
            except Exception:
                log.warning("fleet: repairing unparseable auto-seeded endpoint %r -> %r",
                            seeded.endpoint, endpoint)
                seeded.endpoint = endpoint
            derived = _derive_host_name(endpoint)
            if derived != DEFAULT_HOST_NAME:
                log.info("fleet: renaming auto-seeded host %r -> %r",
                         seeded.name, derived)
                seeded.name = derived
            return derived
        existing = (await db.execute(
            sa_select(func.count()).select_from(Host))).scalar()
        if existing:
            return None
        derived = _derive_host_name(endpoint)
        db.add(Host(name=derived, endpoint=endpoint, enabled=True))
    return derived
